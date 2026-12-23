"""Technologist workflow (v0.7): the scanners' recent exams with flags, reasons for alerts given at scan time,
and a prior-dose check before a patient's next procedure.

The technologist who did the exam is usually the only person who knows why a dose was high (large patient,
repeat for motion, extended range ordered by the radiologist). Capturing that while they still remember lets the
physicist triage alerts without chasing anyone.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from .models import Alert, Patient, SkinDoseMap, Study

REASONS: dict[str, str] = {
    "large_patient": "Large patient (dose expected to be higher)",
    "repeat_motion": "Repeat: patient motion",
    "repeat_contrast": "Repeat: contrast timing / injection",
    "repeat_position": "Repeat: positioning or scan range",
    "extended_range": "Extended scan range clinically needed",
    "radiologist_protocol": "Protocol or extra phase requested by the radiologist",
    "complex_procedure": "Complex procedure (fluoroscopy)",
    "equipment": "Equipment problem (please check the scanner)",
    "wrong_protocol": "Wrong protocol selected",
    "physician_request": "Requested by the operating or ordering physician",
    "other": "Other (see note)",
}
# short labels for the one-tap buttons (v0.14)
SHORT: dict[str, str] = {
    "large_patient": "Large patient", "repeat_motion": "Repeat: motion", "repeat_contrast": "Repeat: contrast",
    "repeat_position": "Repeat: positioning", "extended_range": "Extended range", "radiologist_protocol":
    "Radiologist request", "complex_procedure": "Complex case", "equipment": "Equipment problem",
    "wrong_protocol": "Wrong protocol", "physician_request": "Physician request", "other": "Other…",
}
CT_ONLY = {"repeat_contrast", "repeat_position", "extended_range", "radiologist_protocol", "wrong_protocol"}
XA_ONLY = {"complex_procedure", "physician_request"}
# reasons that point at something the physicist should act on, not just document
NEEDS_PHYSICIST = {"equipment", "wrong_protocol", "other"}


def set_reason(alert: Alert, code: str, text: str, username: str) -> None:
    if code not in REASONS:
        raise ValueError("Unknown reason")
    if code == "other" and not (text or "").strip():
        raise ValueError("Add a short note for 'Other'")
    alert.reason_code = code
    alert.reason_text = (text or "").strip()[:1000] or None
    alert.reason_by = username
    alert.reason_at = datetime.now().replace(microsecond=0)


def recent_studies(session: Session, device_ids: list[int] | None, hours: int = 24) -> list[Study]:
    since = datetime.now() - timedelta(hours=hours)
    q = (select(Study).options(joinedload(Study.device), joinedload(Study.patient), joinedload(Study.alerts))
         .where(Study.study_datetime >= since))
    if device_ids:
        q = q.where(Study.device_id.in_(device_ids))
    return session.scalars(q.order_by(Study.study_datetime.desc()).limit(300)).unique().all()


def awaiting_reason(session: Session, device_ids: list[int] | None, days: int = 7) -> list[Alert]:
    since = datetime.now() - timedelta(days=days)
    # one row per problem: related alerts on the same exam share the leader's reason (v0.14)
    q = (select(Alert).join(Study).where(Alert.reason_code.is_(None), Alert.status == "open", Alert.group_id.is_(None),
                                         Study.study_datetime >= since))
    if device_ids:
        q = q.where(Study.device_id.in_(device_ids))
    return session.scalars(q.order_by(Study.study_datetime.desc()).limit(200)).all()


def _sum(session: Session, patient_id: int, modality: str, col, since: datetime) -> tuple[float, int]:
    total, n = session.execute(select(func.coalesce(func.sum(col), 0.0), func.count(Study.id)).where(
        Study.patient_id == patient_id, Study.modality == modality, Study.study_datetime >= since)).one()
    return float(total), int(n)


def prior_dose(session: Session, patient: Patient, now: datetime | None = None) -> dict:
    """What a technologist or physician should know before this patient's next fluoroscopy or CT."""
    now = now or datetime.now()
    d60, d365 = now - timedelta(days=60), now - timedelta(days=365)
    kar60, n60 = _sum(session, patient.id, "XA", Study.rp_dose_total_gy, d60)
    psd60, _ = _sum(session, patient.id, "XA", Study.psd_gy, d60)
    kar365, n365 = _sum(session, patient.id, "XA", Study.rp_dose_total_gy, d365)
    psd365, _ = _sum(session, patient.id, "XA", Study.psd_gy, d365)
    e365, nct = _sum(session, patient.id, "CT", Study.effective_dose_msv, d365)
    last_xa = session.scalars(select(Study).where(Study.patient_id == patient.id, Study.modality == "XA")
                              .order_by(Study.study_datetime.desc()).limit(5)).all()
    maps = {m.study_id: m.peak_location for m in session.scalars(select(SkinDoseMap).where(
        SkinDoseMap.study_id.in_([st.id for st in last_xa])))} if last_xa else {}
    followups = session.scalars(select(Alert).where(
        Alert.patient_id == patient.id, Alert.requires_followup.is_(True),
        Alert.followup_completed.is_(False))).all()
    if psd60 >= 3 or kar60 >= 5:
        level, advice = "high", ("Prior fluoroscopy in the last 60 days reached skin-injury levels. Tell the "
                                 "operating physician before the procedure, and if possible change the beam angle "
                                 "to avoid the previously irradiated skin. Contact the physicist.")
    elif psd60 >= 1 or kar60 >= 2 or psd365 >= 5:
        level, advice = "elevated", ("Earlier procedures gave this patient a notable skin dose. Make the operating "
                                     "physician aware and use dose-reduction settings.")
    else:
        level, advice = "low", "No prior fluoroscopy dose that needs special precautions."
    return {"kar60": kar60, "psd60": psd60, "n60": n60, "kar365": kar365, "psd365": psd365, "n365": n365,
            "e365": e365, "nct": nct, "last_xa": last_xa, "maps": maps, "followups": followups, "level": level,
            "advice": advice}


def suggest_reasons(session: Session, alert: Alert, username: str | None = None, n: int = 3) -> list[str]:
    return [k for k, _ in rank_reasons(session, alert, username)]


def rank_reasons(session: Session, alert: Alert, username: str | None = None) -> list[tuple[str, float]]:
    """Reasons for the one-tap buttons, most likely first (v0.14).

    Order: what the exam itself suggests (patient size, repeated series, fluoroscopy), then what this
    technologist most often chose for the same rule, then the rest. Only reasons that fit the modality are shown."""
    st = alert.study
    mod = st.modality if st else "CT"
    allowed = [k for k in REASONS if not (mod == "CT" and k in XA_ONLY) and not (mod != "CT" and k in CT_ONLY)]
    score = {k: 0.0 for k in allowed}
    if st is not None:
        size = st.effective_diameter_cm or st.wed_cm
        if (size and size >= 34) or (st.patient_weight_kg and st.patient_weight_kg >= 100):
            score["large_patient"] = score.get("large_patient", 0) + 5
        if mod == "CT":
            from .scorecard import has_repeat

            if has_repeat(st):
                score["repeat_position"] += 3
                score["repeat_motion"] += 3
            ranges = [e.scanning_length_mm for e in st.events if e.scanning_length_mm and not e.is_monitoring]
            if ranges and max(ranges) >= 700:
                score["extended_range"] += 3
        else:
            score["complex_procedure"] = score.get("complex_procedure", 0) + 3
            score["physician_request"] = score.get("physician_request", 0) + 1
    if username:
        q = select(Alert.reason_code, func.count()).where(Alert.reason_by == username, Alert.reason_code.is_not(None))
        if alert.rule_id:
            q = q.where(Alert.rule_id == alert.rule_id)
        for code, cnt in session.execute(q.group_by(Alert.reason_code)).all():
            if code in score:
                score[code] += min(cnt, 10) * 0.2
    score["other"] = -1  # always last
    order = sorted(allowed, key=lambda k: (-score.get(k, 0), allowed.index(k)))
    return [(k, score.get(k, 0)) for k in order]


def set_group_reason(session: Session, alert: Alert, code: str, text: str, username: str) -> int:
    """Give the reason to the alert and to the related alerts of the same problem that have none yet."""
    from .hygiene import group_members

    set_reason(alert, code, text, username)
    n = 1
    leader = session.get(Alert, alert.group_id) if alert.group_id else alert
    for m in ([leader] if leader is not alert else []) + group_members(session, leader):
        if m is not alert and not m.reason_code:
            set_reason(m, code, text, username)
            n += 1
    return n
