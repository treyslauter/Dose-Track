"""Alert rules engine.

Three rule scopes:
  * event      - any single irradiation event exceeds the threshold (e.g. AAPM CT notification values)
  * study      - a study's accumulated value exceeds the threshold (e.g. NCRP 168 / Joint Commission SRDL)
  * cumulative - the patient's total over a trailing window exceeds the threshold
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .dosimetry import is_head_region
from . import hygiene
from .models import Alert, AlertRule, IrradiationEvent, Study

log = logging.getLogger(__name__)

SEVERITIES = ["notice", "warning", "critical"]


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str
    modality: str
    scopes: tuple[str, ...]
    study_attr: str | None = None  # for study/cumulative scope
    event_attr: str | None = None  # for event scope
    scale: float = 1.0  # stored value * scale = displayed value


METRICS: dict[str, Metric] = {
    m.key: m
    for m in [
        # Fluoroscopy / interventional
        Metric("rp_dose_gy", "Reference point air kerma (Ka,r)", "Gy", "XA", ("study", "cumulative", "event"),
               "rp_dose_total_gy", "rp_dose_gy"),
        Metric("rp_dose_max_plane_gy", "Ka,r, highest single plane", "Gy", "XA", ("study",), "rp_dose_max_plane_gy"),
        Metric("kap_gycm2", "Kerma-area product (KAP/DAP)", "Gy·cm²", "XA", ("study", "cumulative", "event"),
               "dap_total_gycm2", "dap_gycm2"),
        Metric("psd_gy", "Estimated peak skin dose (skin dose map)", "Gy", "XA", ("study", "cumulative"), "psd_gy"),
        Metric("fluoro_time_min", "Fluoroscopy time", "min", "XA", ("study", "cumulative"), "fluoro_time_s",
               scale=1 / 60.0),
        # CT
        Metric("ctdivol_mgy", "CTDIvol", "mGy", "CT", ("event",), None, "ctdivol_mgy"),
        Metric("ssde_mgy", "Size-specific dose estimate (SSDE)", "mGy", "CT", ("study", "event"), "ssde_max_mgy",
               "ssde_mgy"),
        Metric("dlp_mgycm", "DLP", "mGy·cm", "CT", ("study", "cumulative", "event"), "dlp_total_mgycm",
               "dlp_mgycm"),
        Metric("ctdivol_sum_mgy", "Summed CTDIvol (all series)", "mGy", "CT", ("study", "cumulative"),
               "ctdivol_sum_mgy"),
        Metric("effective_dose_msv", "Estimated effective dose", "mSv", "CT", ("study", "cumulative"),
               "effective_dose_msv"),
        Metric("monitoring_ctdivol_mgy", "Bolus-tracking / monitoring CTDIvol", "mGy", "CT", ("study",),
               "monitoring_ctdivol_mgy"),
        Metric("global_noise_hu", "Global image noise (3 mm)", "HU", "CT", ("study",), "global_noise_hu"),
        Metric("cms_size_adjusted_dlp", "CMS1074 size-adjusted DLP", "mGy·cm", "CT", ("study",),
               "cms_size_adjusted_dlp"),
    ]
}


def fmt(v: float | None, digits: int = 3) -> str:
    if v is None:
        return "–"
    if v == 0:
        return "0"
    if abs(v) >= 100:
        return f"{v:,.0f}"
    return f"{v:.{digits}g}"


# ----------------------------------------------------------------------------- defaults

DEFAULT_RULES: list[dict] = [
    # ---- Fluoroscopy: NCRP Report 168 / The Joint Commission
    dict(name="Fluoro Ka,r first notification (3 Gy)", modality="XA", scope="study", metric="rp_dose_gy",
         threshold=3.0, severity="warning",
         reference="NCRP Report 168 (2010): first notification at 3 Gy Ka,r, then every 1 Gy",
         description="Reference point air kerma reached the first NCRP 168 notification level."),
    dict(name="Fluoro SRDL: Ka,r ≥ 5 Gy", modality="XA", scope="study", metric="rp_dose_gy", threshold=5.0,
         severity="critical", requires_followup=True,
         reference="NCRP Report 168 substantial radiation dose level (SRDL); TJC follow-up guidance",
         description="Substantial radiation dose level. Document in the record, counsel the patient and arrange "
                     "skin follow-up (typically 2–4 weeks)."),
    dict(name="Fluoro SRDL: KAP ≥ 500 Gy·cm²", modality="XA", scope="study", metric="kap_gycm2", threshold=500.0,
         severity="critical", requires_followup=True,
         reference="NCRP Report 168 SRDL (assumes ~100 cm² field at the skin)",
         description="Kerma-area product reached the NCRP 168 substantial radiation dose level."),
    dict(name="Fluoro time ≥ 60 min", modality="XA", scope="study", metric="fluoro_time_min", threshold=60.0,
         severity="warning", reference="NCRP Report 168 SRDL for fluoroscopy time",
         description="Fluoroscopy time reached 60 minutes."),
    dict(name="Cumulative Ka,r ≥ 5 Gy in 60 days", modality="XA", scope="cumulative", metric="rp_dose_gy",
         threshold=5.0, window_days=60, severity="critical", requires_followup=True,
         reference="NCRP Report 168: consider prior procedures within ~60 days",
         description="The patient's summed Ka,r over the last 60 days reached 5 Gy."),
    dict(name="Cumulative Ka,r ≥ 15 Gy in 12 months (sentinel review)", modality="XA", scope="cumulative",
         metric="rp_dose_gy", threshold=15.0, window_days=365, severity="critical", requires_followup=True,
         reference="The Joint Commission sentinel event: peak skin dose > 15 Gy over 6–12 months",
         description="Ka,r is a conservative surrogate for peak skin dose. Have a physicist estimate peak skin "
                     "dose and decide whether this is a reviewable sentinel event."),
    dict(name="Estimated peak skin dose ≥ 3 Gy", modality="XA", scope="study", metric="psd_gy", threshold=3.0,
         severity="warning", requires_followup=True,
         reference="NCRP 168 / SIR: skin follow-up when peak skin dose may exceed ~3 Gy (estimate from skin dose map)",
         description="Estimated peak skin dose from the skin dose map. Check the map, arrange skin follow-up and "
                     "consider a patient notification letter."),
    dict(name="Cumulative estimated PSD ≥ 15 Gy in 12 months (sentinel review)", modality="XA",
         scope="cumulative", metric="psd_gy", threshold=15.0, window_days=365, severity="critical",
         requires_followup=True,
         reference="The Joint Commission sentinel event: peak skin dose > 15 Gy over 6–12 months",
         description="Sum of estimated peak skin doses (conservative: assumes the peaks overlap). A physicist "
                     "should compare the skin dose maps and decide whether this is a reviewable sentinel event."),
    # ---- CT: AAPM Dose Check notification values (per series CTDIvol) and FDA/AAPM alert value
    dict(name="CT adult head CTDIvol > 80 mGy", modality="CT", scope="event", metric="ctdivol_mgy", threshold=80,
         severity="warning", age_min=6, region="head", protocol_exclude=r"perf",
         reference="AAPM Dose Check notification value, adult head (also applied from age 6: AAPM gives pediatric "
                   "head values only below 6 years)",
         description="A head series exceeded the AAPM notification value."),
    dict(name="CT adult torso CTDIvol > 50 mGy", modality="CT", scope="event", metric="ctdivol_mgy", threshold=50,
         severity="warning", age_min=10, region="nonhead", protocol_exclude=r"cardiac|coronar|heart|ccta|perf",
         size_adjusted=True, reference_diameter_cm=30.0,
         reference="AAPM Dose Check notification value, adult torso (size-adjusted around a 30 cm patient; also "
                   "applied from age 10: AAPM gives pediatric torso values only below 10 years)",
         description="A torso series exceeded the AAPM notification value. When the patient's size is known the "
                     "threshold is scaled with the AAPM 204/220 SSDE factors, so large patients (who need more "
                     "CTDIvol for the same image quality) don't trigger false alerts and small patients are held "
                     "to a lower limit."),
    dict(name="CT pediatric head (<2 y) CTDIvol > 50 mGy", modality="CT", scope="event", metric="ctdivol_mgy",
         threshold=50, severity="warning", age_max=2, region="head",
         reference="AAPM Dose Check notification value, pediatric head < 2 y"),
    dict(name="CT pediatric head (2–5 y) CTDIvol > 60 mGy", modality="CT", scope="event", metric="ctdivol_mgy",
         threshold=60, severity="warning", age_min=2, age_max=6, region="head",
         reference="AAPM Dose Check notification value, pediatric head 2–5 y"),
    dict(name="CT pediatric torso (<10 y, 32 cm) CTDIvol > 10 mGy", modality="CT", scope="event",
         metric="ctdivol_mgy", threshold=10, severity="warning", age_max=10, region="nonhead", phantom="body",
         reference="AAPM Dose Check notification value, pediatric torso < 10 y, 32 cm phantom"),
    dict(name="CT pediatric torso (<10 y, 16 cm) CTDIvol > 25 mGy", modality="CT", scope="event",
         metric="ctdivol_mgy", threshold=25, severity="warning", age_max=10, region="nonhead", phantom="head",
         reference="AAPM Dose Check notification value, pediatric torso < 10 y, 16 cm phantom"),
    dict(name="CT brain perfusion CTDIvol > 600 mGy", modality="CT", scope="event", metric="ctdivol_mgy",
         threshold=600, severity="warning", protocol_include=r"perf",
         reference="AAPM Dose Check notification value, brain perfusion"),
    dict(name="CT cardiac (retrospective) CTDIvol > 150 mGy", modality="CT", scope="event", metric="ctdivol_mgy",
         threshold=150, severity="warning", age_min=18, protocol_include=r"cardiac|coronar|heart|ccta",
         reference="AAPM Dose Check notification value, cardiac retrospectively gated"),
    dict(name="CT cardiac (prospective) CTDIvol > 50 mGy", modality="CT", scope="event", metric="ctdivol_mgy",
         threshold=50, severity="warning", age_min=18,
         protocol_include=r"(?=.*(cardiac|coronar|heart|ccta|calcium))(?=.*(sequenced|stationary))",
         reference="AAPM Dose Check notification value, cardiac prospectively gated (sequential / volume)",
         description="A prospectively gated cardiac series (sequenced or volume acquisition) exceeded the AAPM "
                     "notification value."),
    dict(name="CT summed CTDIvol ≥ 1000 mGy in one exam", modality="CT", scope="study", metric="ctdivol_sum_mgy",
         threshold=1000, severity="critical", requires_followup=True,
         reference="FDA-suggested / AAPM Dose Check alert value (about half the threshold for skin effects)",
         description="Summing every series is conservative: it assumes the series overlapped. Bolus-tracking and "
                     "contrast-monitoring series are left out of the sum. A physicist should review whether the "
                     "same anatomy was scanned."),
    dict(name="CT cumulative estimated E ≥ 100 mSv in 12 months", modality="CT", scope="cumulative",
         metric="effective_dose_msv", threshold=100, window_days=365, severity="notice",
         reference="Local policy (configurable); E from DLP × AAPM Report 96 k-factors",
         description="High cumulative imaging exposure. Consider for justification review of future imaging."),
]


_AGE_GAP_UPGRADE = {"CT adult head CTDIvol > 80 mGy", "CT adult torso CTDIvol > 50 mGy"}


def seed_default_rules(session: Session) -> int:
    existing = {r.name: r for r in session.scalars(select(AlertRule))}
    n = 0
    for spec in DEFAULT_RULES:
        if spec["name"] in existing:
            r = existing[spec["name"]]
            # v0.7 upgrade: close the AAPM pediatric age gap (children 6-17 head, 10-17 torso had no rule)
            if spec["name"] in _AGE_GAP_UPGRADE and r.age_min == 18:
                r.age_min, r.reference = spec["age_min"], spec["reference"]
            # v0.5 upgrade: switch on size adjustment for default rules that have never had it set
            if spec.get("size_adjusted") and r.size_adjusted is None:
                r.size_adjusted, r.reference_diameter_cm = True, spec.get("reference_diameter_cm")
                r.reference, r.description = spec["reference"], spec.get("description")
            continue
        session.add(AlertRule(**spec))
        n += 1
    session.flush()
    return n


# ----------------------------------------------------------------------------- evaluation


def _rx(pattern: str | None, text: str) -> bool:
    if not pattern:
        return False
    try:
        return re.search(pattern, text, re.IGNORECASE) is not None
    except re.error:
        log.warning("Invalid regex in alert rule: %r", pattern)
        return False


def _age_ok(rule: AlertRule, age: float | None) -> bool:
    if age is None:
        # Unknown age: apply adult rules, skip pediatric-only rules
        return rule.age_max is None
    if rule.age_min is not None and age < rule.age_min:
        return False
    if rule.age_max is not None and age >= rule.age_max:
        return False
    return True


def study_size_cm(study: Study) -> float | None:
    """Patient body size used by size-based rules: the diameter used for SSDE."""
    return study.wed_cm


def _size_ok(rule: AlertRule, study: Study) -> bool:
    if rule.size_min_cm is None and rule.size_max_cm is None:
        return True
    d = study_size_cm(study)
    if d is None:
        # Unknown size: apply rules that have no lower bound (the general / small-patient band)
        return rule.size_min_cm is None
    if rule.size_min_cm is not None and d < rule.size_min_cm:
        return False
    if rule.size_max_cm is not None and d >= rule.size_max_cm:
        return False
    return True


def effective_threshold(rule: AlertRule, ev: IrradiationEvent, study: Study) -> tuple[float, str]:
    """Threshold for one CT series. With size adjustment the CTDIvol limit is scaled by
    f(reference diameter) / f(patient diameter) (AAPM 204/220/293 SSDE factors), i.e. the alert compares
    the series' SSDE with the SSDE a reference-size patient would get at the nominal threshold."""
    if not rule.size_adjusted or rule.metric != "ctdivol_mgy":
        return rule.threshold, ""
    from .ssde import conversion_factor

    head = is_head_region(ev.target_region, ev.protocol, ev.phantom)
    d = ev.wed_cm if ev.wed_cm else (study.wed_cm if (study.wed_source or "").endswith("head") == head else None)
    if not d:
        return rule.threshold, "Patient size unknown, nominal threshold used."
    d_ref = rule.reference_diameter_cm or (17.0 if head else 30.0)
    f_ref, f_pat = conversion_factor(d_ref, ev.phantom, head), conversion_factor(d, ev.phantom, head)
    if not f_ref or not f_pat:
        return rule.threshold, ""
    thr = round(rule.threshold * f_ref / f_pat, 1)
    return thr, (f"Threshold size-adjusted from {fmt(rule.threshold)} mGy (for a {d_ref:g} cm patient) to "
                 f"{fmt(thr)} mGy for this patient's {d:g} cm diameter.")


def _event_ok(rule: AlertRule, ev: IrradiationEvent, study: Study) -> bool:
    if rule.phantom and ev.phantom != rule.phantom:
        return False
    if ev.is_monitoring and not rule.include_monitoring and rule.metric != "monitoring_ctdivol_mgy":
        return False
    # acquisition type is included so rules can tell sequenced / volume (prospective) from spiral scans
    text = " ".join(x for x in (ev.protocol, ev.target_region, study.study_description, ev.ct_acquisition_type) if x)
    if rule.region:
        head = is_head_region(ev.target_region, ev.protocol, ev.phantom)
        if rule.region == "head" and not head:
            return False
        if rule.region == "nonhead" and head:
            return False
    if rule.protocol_include and not _rx(rule.protocol_include, text):
        return False
    if rule.protocol_exclude and _rx(rule.protocol_exclude, text):
        return False
    return True


def _study_text_ok(rule: AlertRule, study: Study) -> bool:
    text = " ".join(x for x in (study.study_description, study.procedure_name) if x)
    if rule.protocol_include and not _rx(rule.protocol_include, text):
        return False
    if rule.protocol_exclude and _rx(rule.protocol_exclude, text):
        return False
    return True


def cumulative_value(session: Session, study: Study, metric: Metric, window_days: int) -> tuple[float, int]:
    start = study.study_datetime - timedelta(days=window_days)
    col = getattr(Study, metric.study_attr)
    total, n = session.execute(
        select(func.coalesce(func.sum(col), 0.0), func.count(Study.id)).where(
            Study.patient_id == study.patient_id,
            Study.modality == study.modality,
            Study.study_datetime > start,
            Study.study_datetime <= study.study_datetime,
        )
    ).one()
    return float(total) * metric.scale, int(n)


def _make_alert(rule: AlertRule, study: Study, metric: Metric, value: float, extra: str = "",
                event: IrradiationEvent | None = None, threshold: float | None = None) -> Alert:
    unit = metric.unit
    thr = rule.threshold if threshold is None else threshold
    title = f"{rule.name}: {fmt(value)} {unit}"
    msg = (f"{metric.label} {fmt(value)} {unit} exceeded the threshold of {fmt(thr)} {unit}."
           f"{(' ' + extra) if extra else ''}")
    if rule.description:
        msg += f"\n\n{rule.description}"
    if rule.reference:
        msg += f"\n\nBasis: {rule.reference}"
    return Alert(
        rule_id=rule.id, study_id=study.id, patient_id=study.patient_id, event_id=event.id if event else None,
        severity=rule.severity, title=title, message=msg, metric=metric.key, value=value,
        threshold=thr, requires_followup=rule.requires_followup,
    )


def evaluate_study(session: Session, study: Study, scopes: tuple[str, ...] = ("event", "study", "cumulative"),
                   cascade: bool = True) -> list[Alert]:
    """Evaluate all enabled rules for a study. Returns newly created alerts (already added to the session).

    With ``cascade`` the patient's later studies inside each cumulative window are re-checked too, so
    out-of-order arrival (back-loading history, delayed sends) still produces cumulative alerts.
    """
    session.flush()
    rules = list(session.scalars(select(AlertRule).where(AlertRule.enabled.is_(True),
                                                         AlertRule.modality == study.modality,
                                                         AlertRule.scope.in_(scopes))))
    new: list[Alert] = []
    for rule in rules:
        metric = METRICS.get(rule.metric)
        if metric is None or rule.scope not in metric.scopes:
            continue
        if rule.device_id and rule.device_id != study.device_id:
            continue
        if rule.standard_protocol_id:
            sp = study.standard_protocol
            if sp is None or sp.id != rule.standard_protocol_id:
                continue
        if not _age_ok(rule, study.patient_age_years):
            continue
        if study.modality == "CT" and not _size_ok(rule, study):
            continue

        existing = session.scalar(select(Alert).where(Alert.rule_id == rule.id, Alert.study_id == study.id))

        if rule.scope == "event":
            worst, worst_v, worst_thr, worst_note, worst_margin = None, None, None, "", None
            for ev in study.events:
                v = getattr(ev, metric.event_attr)
                if v is None or not _event_ok(rule, ev, study):
                    continue
                v *= metric.scale
                thr, note = effective_threshold(rule, ev, study)
                thr, hnote = hygiene.expected_high_threshold(rule, study, thr)
                note = " ".join(x for x in (note, hnote) if x)
                if v > thr and (worst_margin is None or v / thr > worst_margin):
                    worst, worst_v, worst_thr, worst_note, worst_margin = ev, v, thr, note, v / thr
            if worst is None:
                continue
            extra = f"Series: {worst.protocol or worst.event_uid}" + (f" ({worst.phantom} phantom)" if worst.phantom else "")
            if worst_note:
                extra += " " + worst_note
            if existing:
                if worst_v > existing.value:
                    existing.value, existing.title = worst_v, f"{rule.name}: {fmt(worst_v)} {metric.unit}"
                continue
            a = _make_alert(rule, study, metric, worst_v, extra, worst, threshold=worst_thr)

        elif rule.scope == "study":
            raw = getattr(study, metric.study_attr)
            if raw is None or not _study_text_ok(rule, study):
                continue
            v = raw * metric.scale
            thr, hnote = hygiene.expected_high_threshold(rule, study, rule.threshold)
            if v < thr:
                continue
            if existing:
                if v > existing.value:
                    existing.value, existing.title = v, f"{rule.name}: {fmt(v)} {metric.unit}"
                continue
            a = _make_alert(rule, study, metric, v, hnote, threshold=thr)

        else:  # cumulative
            window = rule.window_days or 365
            v, n = cumulative_value(session, study, metric, window)
            # Needs at least two studies: a single study is already covered by the study-scope rules
            if v < rule.threshold or n < 2:
                continue
            if existing:
                if v > existing.value:
                    existing.value, existing.title = v, f"{rule.name}: {fmt(v)} {metric.unit}"
                continue
            # One alert per patient per window: skip if this rule already fired for a study inside the window
            prior = session.scalar(
                select(Alert.id).join(Study, Alert.study_id == Study.id).where(
                    Alert.rule_id == rule.id,
                    Alert.patient_id == study.patient_id,
                    Study.study_datetime > study.study_datetime - timedelta(days=window),
                    Study.study_datetime <= study.study_datetime + timedelta(days=window),
                )
            )
            if prior:
                continue
            extra = f"{n} {study.modality} stud{'y' if n == 1 else 'ies'} in the {window}-day window ending with this one."
            a = _make_alert(rule, study, metric, v, extra)

        session.add(a)
        session.flush()
        hygiene.apply(session, a, rule, study)
        new.append(a)
    session.flush()

    windows = [r.window_days or 365 for r in rules if r.scope == "cumulative"]
    if cascade and windows:
        later = session.scalars(select(Study).where(
            Study.patient_id == study.patient_id, Study.modality == study.modality, Study.id != study.id,
            Study.study_datetime >= study.study_datetime,
            Study.study_datetime <= study.study_datetime + timedelta(days=max(windows)),
        ).order_by(Study.study_datetime))
        for other in list(later):
            new.extend(evaluate_study(session, other, scopes=("cumulative",), cascade=False))
    return new


def reevaluate_all(session: Session) -> int:
    """Re-run all rules against every study (after rule changes). Returns count of new alerts."""
    n = 0
    for study in session.scalars(select(Study).order_by(Study.study_datetime)):
        n += len(evaluate_study(session, study))
    return n


def metric_choices() -> list[tuple[str, str]]:
    return [(m.key, f"{m.modality} · {m.label} ({m.unit})") for m in METRICS.values()]


MetricGetter = Callable[[Study], float | None]
