"""Read-side queries shared by the UI and the API."""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from .models import Alert, Device, IrradiationEvent, Patient, Study


def study_query(db: Session, *, modality=None, device_id=None, date_from=None, date_to=None, q=None,
                alerted=False, standard_protocol_id=None):
    stmt = select(Study).join(Patient).options(joinedload(Study.patient), joinedload(Study.device))
    if modality:
        stmt = stmt.where(Study.modality == modality)
    if device_id:
        stmt = stmt.where(Study.device_id == int(device_id))
    if date_from:
        stmt = stmt.where(Study.study_datetime >= date_from)
    if date_to:
        stmt = stmt.where(Study.study_datetime < date_to + timedelta(days=1))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Patient.patient_id.ilike(like), Patient.name.ilike(like),
                              Study.accession_number.ilike(like), Study.study_description.ilike(like)))
    if alerted:
        stmt = stmt.where(Study.id.in_(select(Alert.study_id)))
    if standard_protocol_id:
        from .models import ProtocolMapping

        stmt = stmt.where(Study.protocol_mapping_id.in_(select(ProtocolMapping.id).where(
            ProtocolMapping.standard_protocol_id == int(standard_protocol_id),
            ProtocolMapping.status.in_(("approved", "auto")))))
    return stmt.order_by(Study.study_datetime.desc())


def dashboard_stats(db: Session, days: int = 30) -> dict:
    since = datetime.now() - timedelta(days=days)
    by_mod = dict(db.execute(select(Study.modality, func.count()).where(Study.study_datetime >= since)
                             .group_by(Study.modality)).all())
    open_by_sev = dict(db.execute(select(Alert.severity, func.count()).where(Alert.status == "open")
                                  .group_by(Alert.severity)).all())
    followups = db.scalar(select(func.count()).select_from(Alert).where(
        Alert.requires_followup.is_(True), Alert.followup_completed.is_(False), Alert.status != "resolved")) or 0
    # weekly counts per modality for the last 26 weeks
    start = (datetime.now() - timedelta(weeks=26)).replace(hour=0, minute=0, second=0, microsecond=0)
    start -= timedelta(days=start.weekday())
    rows = db.execute(select(Study.study_datetime, Study.modality).where(Study.study_datetime >= start)).all()
    weeks = [start + timedelta(weeks=i) for i in range(27)]
    series = defaultdict(lambda: [0] * len(weeks))
    for dt, mod in rows:
        idx = (dt - start).days // 7
        if 0 <= idx < len(weeks):
            series[mod][idx] += 1
    return {
        "days": days,
        "by_modality": by_mod,
        "total": sum(by_mod.values()),
        "open_by_severity": open_by_sev,
        "open_total": sum(open_by_sev.values()),
        "followups": followups,
        "weekly": {"labels": [w.strftime("%d %b") for w in weeks], "series": dict(series)},
    }


def patient_history(db: Session, patient: Patient) -> dict:
    studies = sorted(patient.studies, key=lambda s: s.study_datetime)

    def rolling(modality: str, attr: str, window: int):
        out = []
        sel = [s for s in studies if s.modality == modality]
        for s in sel:
            lo = s.study_datetime - timedelta(days=window)
            out.append(sum((getattr(o, attr) or 0) for o in sel if lo < o.study_datetime <= s.study_datetime))
        return [{"date": s.study_datetime.strftime("%Y-%m-%d"), "label": s.study_description or s.modality,
                 "value": getattr(s, attr), "rolling": r, "id": s.id} for s, r in zip(sel, out)]

    xa = rolling("XA", "rp_dose_total_gy", 365)
    ct = rolling("CT", "effective_dose_msv", 365)
    now = datetime.now()

    def total(modality, attr, days):
        return sum((getattr(s, attr) or 0) for s in studies
                   if s.modality == modality and s.study_datetime > now - timedelta(days=days))

    return {
        "xa": xa, "ct": ct,
        "totals": {
            "xa_kar_60": total("XA", "rp_dose_total_gy", 60), "xa_kar_365": total("XA", "rp_dose_total_gy", 365),
            "xa_kap_365": total("XA", "dap_total_gycm2", 365),
            "ct_dlp_365": total("CT", "dlp_total_mgycm", 365), "ct_e_365": total("CT", "effective_dose_msv", 365),
            "ct_e_all": sum((s.effective_dose_msv or 0) for s in studies if s.modality == "CT"),
            "n_xa": sum(1 for s in studies if s.modality == "XA"), "n_ct": sum(1 for s in studies if s.modality == "CT"),
        },
    }


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p
    f = int(k)
    c = min(f + 1, len(vals) - 1)
    return vals[f] + (vals[c] - vals[f]) * (k - f)


def _summ(modality: str, ss: list[Study]) -> dict:
    if modality == "CT":
        dlp = [s.dlp_total_mgycm for s in ss if s.dlp_total_mgycm is not None]
        ctdi = [s.ctdivol_max_mgy for s in ss if s.ctdivol_max_mgy is not None]
        e = [s.effective_dose_msv for s in ss if s.effective_dose_msv is not None]
        return dict(n=len(ss), dlp_median=_pct(dlp, .5), dlp_p75=_pct(dlp, .75), ctdi_median=_pct(ctdi, .5),
                    ctdi_p75=_pct(ctdi, .75), e_median=_pct(e, .5))
    kar = [s.rp_dose_total_gy for s in ss if s.rp_dose_total_gy is not None]
    kap = [s.dap_total_gycm2 for s in ss if s.dap_total_gycm2 is not None]
    ft = [s.fluoro_time_s / 60 for s in ss if s.fluoro_time_s is not None]
    return dict(n=len(ss), kar_median=_pct(kar, .5), kar_p75=_pct(kar, .75), kap_median=_pct(kap, .5),
                kap_p75=_pct(kap, .75), ft_median=_pct(ft, .5), ft_p75=_pct(ft, .75))


def protocol_stats(db: Session, modality: str, date_from=None, date_to=None, device_id=None,
                   group: str = "standard", adults_only: bool = False) -> list[dict]:
    """Median and 75th percentile per protocol, with a per-scanner breakdown — the basis for local DRLs.

    group="standard": rows are standard protocols (all scanner spellings rolled up), each with scanner sub-rows.
    group="raw": rows are the raw study descriptions per scanner (as the scanners named them).
    Studies whose protocol name is marked "ignored" (QA, phantom, test) are left out.
    """
    from .models import ProtocolMapping

    stmt = (select(Study).options(joinedload(Study.device),
                                  joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
            .where(Study.modality == modality))
    if date_from:
        stmt = stmt.where(Study.study_datetime >= date_from)
    if date_to:
        stmt = stmt.where(Study.study_datetime < date_to + timedelta(days=1))
    if device_id:
        stmt = stmt.where(Study.device_id == int(device_id))
    if adults_only:
        stmt = stmt.where(Study.patient_age_years >= 18)
    studies = [s for s in db.scalars(stmt).unique()
               if not (s.protocol_mapping is not None and s.protocol_mapping.status == "ignored")]

    out = []
    if group == "raw":
        groups: dict[tuple, list[Study]] = defaultdict(list)
        for s in studies:
            groups[(s.device.label, s.study_description or "(no description)")].append(s)
        for (dev, desc), ss in groups.items():
            out.append(dict(device=dev, description=desc, **_summ(modality, ss)))
        out.sort(key=lambda r: (-r["n"], r["device"], r["description"]))
        return out

    by_std: dict[object, list[Study]] = defaultdict(list)
    for s in studies:
        sp = s.standard_protocol
        by_std[sp.id if sp else None].append(s)
    for key, ss in by_std.items():
        sp = ss[0].standard_protocol if key is not None else None
        devs: dict[str, list[Study]] = defaultdict(list)
        names: dict[str, set] = defaultdict(set)
        for s in ss:
            devs[s.device.label].append(s)
            names[s.device.label].add(s.study_description or "(no description)")
        row = dict(protocol_id=key, protocol=sp.name if sp else "Not yet grouped (review protocol names)",
                   drl_ctdivol=sp.drl_ctdivol_mgy if sp else None, drl_dlp=sp.drl_dlp_mgycm if sp else None,
                   drl_kar=sp.drl_kar_gy if sp else None, drl_kap=sp.drl_kap_gycm2 if sp else None,
                   drl_source=sp.drl_source if sp else None, **_summ(modality, ss))
        row["devices"] = sorted(
            (dict(device=d, names=sorted(names[d]), **_summ(modality, v)) for d, v in devs.items()),
            key=lambda r: -r["n"])
        out.append(row)
    out.sort(key=lambda r: (r["protocol_id"] is None, -r["n"]))
    return out


def median(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


__all__ = ["study_query", "dashboard_stats", "patient_history", "protocol_stats", "Device", "IrradiationEvent"]
