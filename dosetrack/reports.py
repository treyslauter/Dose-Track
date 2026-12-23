"""Monthly and annual physics reports, generated automatically and ready to sign (v0.14).

Monthly (radiation safety committee packet), drafted on day DOSETRACK_REPORT_DAY (default 2) for the previous
month. Annual, drafted on 15 January for the previous year. Physicists get an internal e-mail (no patient data)
when a draft is ready, and it also appears in the review queue.

Contents: exam volume, significant dose events (fluoroscopy Ka,r ≥ 5 Gy or peak skin dose ≥ 3 Gy, possible
sentinel events > 15 Gy, CT notification-level alerts) with follow-up status, alert outcomes, skin follow-ups,
reference level comparison, drift signals and protocol changes, physics survey status, the CMS1074 estimate and a
documentation checklist for accreditation (The Joint Commission, ACR). The annual report adds the yearly trend and
suggested local reference level updates (ICRP 135), which a physicist can apply one by one.

Patient names and IDs are never in a report: significant events are listed by accession number.

The accreditation references are short descriptions, editable on the Reports page (setting report_refs), because
standard and element-of-performance numbers change between editions.

A draft is rebuilt from the database whenever someone presses "Rebuild". Signing freezes the report: the HTML is
stored with its SHA-256 and the signer's name and time. Rebuilding a signed report makes a new revision.
"""

from __future__ import annotations

import hashlib
import json
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import (Alert, AppSetting, FleetSignal, PhysicsReport, ProtocolChange, ProtocolMapping,
                     ProtocolProposal, SkinFollowup, StandardProtocol, Study)

DEFAULT_REFS = {
    "ct_recorded": "The Joint Commission, diagnostic imaging: CT dose index (CTDIvol, DLP) recorded for every exam",
    "ct_incidents": "The Joint Commission, diagnostic imaging: dose incidents above the expected range reviewed",
    "fluoro_recorded": "The Joint Commission, diagnostic imaging: fluoroscopy dose (Ka,r, KAP or time) recorded",
    "sentinel": "The Joint Commission sentinel event policy: prolonged fluoroscopy, > 15 Gy to a single field",
    "survey": "The Joint Commission and ACR: physicist performance evaluation of each CT and fluoroscopy unit, at "
              "least annually",
    "protocols": "The Joint Commission and ACR CT accreditation: CT protocols reviewed with the physicist and "
                 "radiologist",
    "drl": "ACR–AAPM practice parameters / ACR Dose Index Registry: doses compared with reference levels",
}
SRDL_KAR_GY, SRDL_PSD_GY, SENTINEL_GY = 5.0, 3.0, 15.0


def refs(db: Session) -> dict:
    row = db.get(AppSetting, "report_refs")
    out = dict(DEFAULT_REFS)
    if row and row.value:
        try:
            out.update({k: v for k, v in json.loads(row.value).items() if k in DEFAULT_REFS and isinstance(v, str)})
        except ValueError:
            pass
    return out


def period_bounds(kind: str, period: str) -> tuple[date, date]:
    if kind == "annual":
        y = int(period)
        return date(y, 1, 1), date(y, 12, 31)
    y, m = (int(x) for x in period.split("-"))
    start = date(y, m, 1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


def previous_period(kind: str, today: date | None = None) -> str:
    today = today or date.today()
    if kind == "annual":
        return str(today.year - 1)
    first = today.replace(day=1) - timedelta(days=1)
    return first.strftime("%Y-%m")


def _q(vals: list[float], p: float) -> float | None:
    v = sorted(vals)
    if not v:
        return None
    i = (len(v) - 1) * p / 100
    lo, hi = int(i), min(int(i) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (i - lo)


def _r(v, d=2):
    return round(v, d) if isinstance(v, (int, float)) else v


def build_data(db: Session, kind: str, period: str, site: str = "") -> dict:
    from . import ecqm, sites, surveys
    from .anatomy import centering_flag  # noqa: F401  (kept for parity with the monthly summary)

    start, end = period_bounds(kind, period)
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(end + timedelta(days=1), datetime.min.time())
    dev_ids = sites.device_ids(db, site or None)
    q = (select(Study).options(joinedload(Study.device), joinedload(Study.alerts),
                               joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
         .where(Study.study_datetime >= t0, Study.study_datetime < t1))
    if dev_ids is not None:
        q = q.where(Study.device_id.in_(dev_ids or [-1]))
    studies = list(db.scalars(q).unique())

    # volume
    by_dev = defaultdict(lambda: defaultdict(int))
    for s in studies:
        by_dev[s.device.label if s.device else "?"][s.modality] += 1
    volume = [{"scanner": d, "CT": c.get("CT", 0), "XA": c.get("XA", 0), "DX": c.get("DX", 0),
               "total": sum(c.values())} for d, c in sorted(by_dev.items())]
    # time series: weeks for a month, months for a year
    if kind == "annual":
        buckets = [date(start.year, m, 1).strftime("%Y-%m") for m in range(1, 13)]

        def bkey(s):
            return s.study_datetime.strftime("%Y-%m")
    else:
        wk0 = start - timedelta(days=start.weekday())
        buckets = []
        w = wk0
        while w <= end:
            buckets.append(w.isoformat())
            w += timedelta(days=7)

        def bkey(s):
            d = s.study_datetime.date()
            return (d - timedelta(days=d.weekday())).isoformat()
    ex_b = defaultdict(lambda: defaultdict(int))
    al_b = defaultdict(int)
    for s in studies:
        ex_b[bkey(s)][s.modality] += 1
        al_b[bkey(s)] += sum(1 for a in s.alerts if a.group_id is None)
    series = {"labels": buckets,
              "ct": [ex_b[b].get("CT", 0) for b in buckets], "xa": [ex_b[b].get("XA", 0) for b in buckets],
              "alerts_per_100": [round(100 * al_b[b] / sum(ex_b[b].values()), 2) if sum(ex_b[b].values()) else None
                                 for b in buckets]}

    # significant events
    fu = {f.alert_id: f for f in db.scalars(select(SkinFollowup))}
    sig = []
    for s in studies:
        if s.modality == "XA" and ((s.rp_dose_total_gy or 0) >= SRDL_KAR_GY or (s.psd_gy or 0) >= SRDL_PSD_GY):
            fa = next((a for a in s.alerts if a.requires_followup), None)
            f = fu.get(fa.id) if fa else None
            sig.append({"kind": "fluoro", "accession": s.accession_number or f"study {s.id}",
                        "date": s.study_datetime.strftime("%Y-%m-%d"), "scanner": s.device.label if s.device else "?",
                        "procedure": (s.standard_protocol.name if s.standard_protocol else s.study_description) or "",
                        "kar_gy": _r(s.rp_dose_total_gy), "psd_gy": _r(s.psd_gy),
                        "sentinel": (s.psd_gy or 0) > SENTINEL_GY,
                        "followup": (f.status if f else ("completed" if fa and fa.followup_completed else
                                                         ("not started" if fa else "no alert"))),
                        "finding": f.finding if f else None, "study_id": s.id})
        elif s.modality == "CT":
            crit = [a for a in s.alerts if a.severity == "critical"]
            if crit:
                a = crit[0]
                sig.append({"kind": "ct", "accession": s.accession_number or f"study {s.id}",
                            "date": s.study_datetime.strftime("%Y-%m-%d"),
                            "scanner": s.device.label if s.device else "?",
                            "procedure": (s.standard_protocol.name if s.standard_protocol else s.study_description) or "",
                            "alert": a.title, "value": _r(a.value), "threshold": _r(a.threshold),
                            "outcome": a.outcome or a.status, "reason": a.reason_code, "study_id": s.id})

    # alerts by rule
    alerts = [a for s in studies for a in s.alerts]
    by_rule = defaultdict(list)
    for a in alerts:
        by_rule[(a.rule.name if a.rule else a.metric, a.severity)].append(a)
    alert_rows = []
    for (rule, sev), al in sorted(by_rule.items(), key=lambda kv: -len(kv[1])):
        closed = [a for a in al if a.status != "open"]
        hrs = [((a.acknowledged_at or a.resolved_at) - a.created_at).total_seconds() / 3600 for a in closed
               if (a.acknowledged_at or a.resolved_at) and a.created_at]
        oc = defaultdict(int)
        for a in closed:
            oc[a.outcome or "none"] += 1
        alert_rows.append({"rule": rule, "severity": sev, "raised": len(al), "closed": len(closed),
                           "appropriate": oc["appropriate"], "action": oc["action"], "false_alarm": oc["false_alarm"],
                           "median_hours": _r(statistics.median(hrs), 1) if hrs else None})
    n_ex = len(studies)
    n_lead = sum(1 for a in alerts if a.group_id is None)

    # follow-ups
    fus = [f for f in fu.values() if f.study_id in {s.id for s in studies}]
    followups = {"started": len(fus), "complete": sum(f.status == "complete" for f in fus),
                 "open": sum(f.status == "open" for f in fus),
                 "findings": dict(sorted(defaultdict(int, {k: sum(f.finding == k for f in fus)
                                                           for k in {f.finding for f in fus if f.finding}}).items()))}

    # reference levels (adult CT, fluoro)
    by_sp = defaultdict(list)
    for s in studies:
        if s.standard_protocol and (s.modality != "CT" or (s.patient_age_years or 30) >= 18):
            by_sp[s.standard_protocol.id].append(s)
    ref_rows = []
    for sid, ss in sorted(by_sp.items(), key=lambda kv: -len(kv[1])):
        sp = ss[0].standard_protocol
        if sp.modality == "CT":
            c = [s.ctdivol_max_mgy for s in ss if s.ctdivol_max_mgy]
            dl = [s.dlp_total_mgycm for s in ss if s.dlp_total_mgycm]
            ref_rows.append({"protocol": sp.name, "modality": "CT", "n": len(ss), "q1": "CTDIvol", "u1": "mGy",
                             "median1": _r(statistics.median(c)) if c else None, "p75_1": _r(_q(c, 75)),
                             "ref1": sp.drl_ctdivol_mgy, "median2": _r(statistics.median(dl), 0) if dl else None,
                             "p75_2": _r(_q(dl, 75), 0), "ref2": sp.drl_dlp_mgycm, "q2": "DLP", "u2": "mGy·cm",
                             "source": sp.drl_source})
        else:
            k = [s.rp_dose_total_gy for s in ss if s.rp_dose_total_gy]
            p = [s.dap_total_gycm2 for s in ss if s.dap_total_gycm2]
            ref_rows.append({"protocol": sp.name, "modality": sp.modality, "n": len(ss), "q1": "Ka,r", "u1": "Gy",
                             "median1": _r(statistics.median(k)) if k else None, "p75_1": _r(_q(k, 75)),
                             "ref1": sp.drl_kar_gy, "median2": _r(statistics.median(p), 1) if p else None,
                             "p75_2": _r(_q(p, 75), 1), "ref2": sp.drl_kap_gycm2, "q2": "KAP", "u2": "Gy·cm²",
                             "source": sp.drl_source})
    for r in ref_rows:
        r["over"] = bool(r["median1"] and r["ref1"] and r["median1"] > r["ref1"])

    # drift, protocol changes, proposals
    fq = select(FleetSignal).options(joinedload(FleetSignal.device), joinedload(FleetSignal.standard_protocol)).where(
        FleetSignal.week_start >= start, FleetSignal.week_start <= end)
    if dev_ids is not None:
        fq = fq.where(FleetSignal.device_id.in_(dev_ids or [-1]))
    drift = [{"scanner": f.device.label, "protocol": f.standard_protocol.name if f.standard_protocol else "?",
              "metric": f.metric, "rule": f.rule, "direction": f.direction, "week": f.week_start.isoformat(),
              "status": f.status} for f in db.scalars(fq)]
    cq = select(ProtocolChange).options(joinedload(ProtocolChange.device), joinedload(ProtocolChange.standard_protocol)
                                        ).where(ProtocolChange.changed_on >= start, ProtocolChange.changed_on <= end)
    changes = [{"date": c.changed_on.isoformat(), "scanner": c.device.label if c.device else "all",
                "protocol": c.standard_protocol.name if c.standard_protocol else "", "kind": c.kind,
                "description": c.description, "status": c.status}
               for c in db.scalars(cq) if dev_ids is None or c.device_id in dev_ids or c.device_id is None]
    props = [{"title": p.title, "status": p.status, "implemented_on": p.implemented_on.isoformat() if p.implemented_on else None,
              "result": next((f"{r['label']}: {r['change_pct']:+.1f} % (predicted {r['predicted_pct']:+d} %)"
                              for r in (p.comparison or {}).get("rows", [])
                              if r["key"] == "ctdivol_norm" and r["change_pct"] is not None
                              and r["predicted_pct"] is not None), None)}
             for p in db.scalars(select(ProtocolProposal).where(ProtocolProposal.proposed_at < t1))
             if (p.implemented_on and start <= p.implemented_on <= end) or p.status in ("submitted", "approved")
             or (p.status == "verified" and p.compared_at and t0 <= p.compared_at < t1 + timedelta(days=40))]

    # surveys (as of the end of the period)
    units = surveys.unit_status(db, today=end, device_ids=dev_ids)
    survey_rows = [{"unit": u["device"].label, "category": u["device"].category,
                    "last": u["last"].survey_date.isoformat() if u["last"] else None, "due": u["due"],
                    "flags": [f[1] for f in u["flags"]]} for u in units]

    # CMS1074
    try:
        cms = ecqm.report(db, start, end)
        cms_out = {"den": cms["den"], "num": cms["num"], "rate": _r(cms["rate"], 1)}
    except Exception:  # pragma: no cover - the report must not fail because of one section
        cms_out = None

    # documentation checklist
    ct = [s for s in studies if s.modality == "CT"]
    xa = [s for s in studies if s.modality == "XA"]
    ct_al = [a for s in ct for a in s.alerts if a.group_id is None]
    r_ = refs(db)

    def pct(a, b):
        return round(100 * a / b, 1) if b else "—"

    checklist = [
        {"key": "ct_recorded", "ref": r_["ct_recorded"],
         "evidence": f"{pct(sum(1 for s in ct if s.ctdivol_max_mgy is not None and s.dlp_total_mgycm is not None), len(ct))} % "
                     f"of {len(ct)} CT exams have CTDIvol and DLP", "ok": all(s.dlp_total_mgycm is not None for s in ct)},
        {"key": "ct_incidents", "ref": r_["ct_incidents"],
         "evidence": f"{len(ct_al)} CT alerts; {sum(a.status != 'open' for a in ct_al)} reviewed with an outcome recorded",
         "ok": all(a.status != "open" for a in ct_al)},
        {"key": "fluoro_recorded", "ref": r_["fluoro_recorded"],
         "evidence": f"{pct(sum(1 for s in xa if s.rp_dose_total_gy is not None or s.dap_total_gycm2 is not None), len(xa))} % "
                     f"of {len(xa)} fluoroscopy exams have Ka,r or KAP",
         "ok": all(s.rp_dose_total_gy is not None or s.dap_total_gycm2 is not None for s in xa)},
        {"key": "sentinel", "ref": r_["sentinel"],
         "evidence": f"{sum(e.get('sentinel', False) for e in sig)} exams with estimated peak skin dose above 15 Gy",
         "ok": not any(e.get("sentinel") for e in sig)},
        {"key": "survey", "ref": r_["survey"],
         "evidence": f"{sum(u['due'] != 'overdue' for u in survey_rows)} of {len(survey_rows)} units surveyed in the "
                     f"last 12 months; {sum(bool(u['flags']) for u in survey_rows)} with calibration flags",
         "ok": all(u["due"] != "overdue" and not u["flags"] for u in survey_rows)},
        {"key": "protocols", "ref": r_["protocols"],
         "evidence": f"{len(changes)} protocol changes logged; {len(props)} change proposals in progress or finished",
         "ok": None},
        {"key": "drl", "ref": r_["drl"],
         "evidence": f"{sum(1 for r in ref_rows if r['ref1'])} of {len(ref_rows)} exam types have a reference level; "
                     f"{sum(r['over'] for r in ref_rows)} with the median above it",
         "ok": not any(r["over"] for r in ref_rows)},
    ]

    data = {"kind": kind, "period": period, "site": site, "start": start.isoformat(), "end": end.isoformat(),
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"), "exams": n_ex,
            "exams_ct": len(ct), "exams_xa": len(xa), "alerts": n_lead,
            "alerts_per_100": round(100 * n_lead / n_ex, 2) if n_ex else None, "volume": volume, "series": series,
            "significant": sig, "alert_rows": alert_rows, "followups": followups, "reference": ref_rows,
            "drift": drift, "changes": changes, "proposals": props, "surveys": survey_rows, "cms": cms_out,
            "checklist": checklist}
    if kind == "annual":
        data["drl_updates"] = drl_suggestions(db, start, end, dev_ids)
    return data


def drl_suggestions(db: Session, start: date, end: date, dev_ids: list[int] | None = None, min_n: int = 20,
                    min_room: int = 10) -> list[dict]:
    """Suggested local reference levels (ICRP 135): with two or more scanners that each did at least min_room
    adult exams, the 75th percentile of the scanners' medians; with one scanner, its median (a 'typical value')."""
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(end + timedelta(days=1), datetime.min.time())
    q = (select(Study).options(joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
         .where(Study.study_datetime >= t0, Study.study_datetime < t1))
    if dev_ids is not None:
        q = q.where(Study.device_id.in_(dev_ids or [-1]))
    by = defaultdict(lambda: defaultdict(list))
    for s in db.scalars(q).unique():
        sp = s.standard_protocol
        if sp is None or (s.modality == "CT" and (s.patient_age_years or 30) < 18):
            continue
        by[sp.id][s.device_id].append(s)
    out = []
    for sid, rooms in by.items():
        sp = db.get(StandardProtocol, sid)
        n = sum(len(v) for v in rooms.values())
        if n < min_n:
            continue
        if sp.modality == "CT":
            fields = [("drl_ctdivol_mgy", "CTDIvol", "mGy", lambda s: s.ctdivol_max_mgy, 1),
                      ("drl_dlp_mgycm", "DLP", "mGy·cm", lambda s: s.dlp_total_mgycm, 0)]
        else:
            fields = [("drl_kar_gy", "Ka,r", "Gy", lambda s: s.rp_dose_total_gy, 2),
                      ("drl_kap_gycm2", "KAP", "Gy·cm²", lambda s: s.dap_total_gycm2, 1)]
        for col, label, unit, get, digits in fields:
            meds = [statistics.median(v) for ss in rooms.values() if len(ss) >= min_room
                    and (v := [x for x in (get(s) for s in ss) if x is not None])]
            allv = [x for ss in rooms.values() for x in (get(s) for s in ss) if x is not None]
            if not allv:
                continue
            if len(meds) >= 2:
                prop, basis, kind = (_q(meds, 75), f"75th percentile of {len(meds)} scanners' medians (ICRP 135 local DRL)",
                                     "drl")
            else:
                # one room: ICRP 135 'typical value' — compare it with the DRL, don't replace the DRL with it
                prop, basis, kind = (statistics.median(allv), "median of all exams: ICRP 135 typical value (one "
                                     "scanner), for comparison only, not a reference level", "typical")
            cur = getattr(sp, col)
            out.append({"sp_id": sid, "protocol": sp.name, "modality": sp.modality, "field": col, "quantity": label,
                        "unit": unit, "n": n, "current": cur, "current_source": sp.drl_source,
                        "proposed": round(prop, digits) if digits else round(prop), "basis": basis, "kind": kind,
                        "change_pct": round((prop / cur - 1) * 100) if cur else None})
    out.sort(key=lambda r: (r["modality"], r["protocol"], r["quantity"]))
    return out


def apply_drl(db: Session, sp_id: int, field: str, value: float, period: str, username: str) -> StandardProtocol:
    if field not in ("drl_ctdivol_mgy", "drl_dlp_mgycm", "drl_kar_gy", "drl_kap_gycm2"):
        raise ValueError("Unknown reference level")
    sp = db.get(StandardProtocol, sp_id)
    if sp is None or not value or value <= 0:
        raise ValueError("Unknown exam or value")
    setattr(sp, field, float(value))
    sp.drl_source = f"Local reference level (ICRP 135) from the {period} report, set by {username} " \
                    f"on {date.today():%Y-%m-%d}"[:255]
    return sp


# ----------------------------------------------------------------------------- report records


def generate(db: Session, kind: str, period: str, site: str = "", by: str = "scheduler") -> PhysicsReport:
    data = build_data(db, kind, period, site)
    cur = db.scalars(select(PhysicsReport).where(PhysicsReport.kind == kind, PhysicsReport.period == period,
                                                 PhysicsReport.site == site)
                     .order_by(PhysicsReport.revision.desc())).first()
    if cur is not None and cur.status == "draft":
        cur.data, cur.generated_by, cur.generated_at = data, by, datetime.now().replace(microsecond=0)
        return cur
    rep = PhysicsReport(kind=kind, period=period, site=site, revision=(cur.revision + 1) if cur else 1, data=data,
                        status="draft", generated_by=by, generated_at=datetime.now().replace(microsecond=0))
    db.add(rep)
    db.flush()
    return rep


def title(rep: PhysicsReport) -> str:
    base = ("Radiation safety committee report, " + datetime.strptime(rep.period, "%Y-%m").strftime("%B %Y")
            if rep.kind == "monthly" else f"Annual medical physics dose report, {rep.period}")
    return base + (f" — {rep.site}" if rep.site else "") + (f" (revision {rep.revision})" if rep.revision > 1 else "")


def charts(data: dict) -> dict:
    from .svgchart import bars, lines

    s = data["series"]
    xt = "Month" if data["kind"] == "annual" else "Week starting (date)"
    labels = [lab[5:] if data["kind"] == "monthly" else lab for lab in s["labels"]]
    hrefs, ahrefs = [], []
    for lab in s["labels"]:
        if data["kind"] == "annual":
            a = date.fromisoformat(lab + "-01")
            b = (a.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        else:
            a = date.fromisoformat(lab)
            b = a + timedelta(days=6)
        hrefs.append(f"/studies?date_from={a}&date_to={b}")
        ahrefs.append(f"/alerts?status=&date_from={a}&date_to={b}")
    return {"volume": bars(labels, {"CT": s["ct"], "Fluoroscopy": s["xa"]}, xt, "Exams (count)", "exams", hrefs=hrefs),
            "alerts": lines(labels, {"Alerts per 100 exams": s["alerts_per_100"]}, xt, "Alerts (per 100 exams)",
                            "per 100 exams", hrefs=ahrefs)}


def sign(db: Session, rep: PhysicsReport, html: str, signer: str) -> None:
    if rep.status != "draft":
        raise ValueError("Only a draft can be signed")
    rep.html = html
    rep.sha256 = hashlib.sha256(html.encode("utf-8")).hexdigest()
    rep.status, rep.signed_by, rep.signed_at = "signed", signer, datetime.now().replace(microsecond=0)
    for old in db.scalars(select(PhysicsReport).where(PhysicsReport.kind == rep.kind, PhysicsReport.period == rep.period,
                                                      PhysicsReport.site == rep.site, PhysicsReport.id != rep.id,
                                                      PhysicsReport.status == "signed")):
        old.status = "superseded"


def due_drafts(db: Session, today: date | None = None, report_day: int = 2) -> list[PhysicsReport]:
    """Drafts the scheduler should create today (previous month from report_day; previous year from 15 Jan)."""
    today = today or date.today()
    made = []
    plan = []
    if today.day >= report_day:
        plan.append(("monthly", previous_period("monthly", today)))
    if today.month > 1 or today.day >= 15:
        plan.append(("annual", previous_period("annual", today)))
    for kind, period in plan:
        exists = db.scalars(select(PhysicsReport).where(PhysicsReport.kind == kind, PhysicsReport.period == period,
                                                        PhysicsReport.site == "")).first()
        if exists is None:
            made.append(generate(db, kind, period, "", "scheduler"))
    return made


def start_scheduler():
    """Background thread: draft due reports and refresh protocol-change comparisons, hourly."""
    import logging
    import threading
    import time

    from .config import get_settings
    from .db import session_scope

    day = get_settings().report_day
    if day < 0:
        return None

    def loop():
        while True:
            try:
                with session_scope() as s:
                    made = due_drafts(s, report_day=day)
                    from .proposals import refresh_all

                    refresh_all(s)
                    titles = [title(r) for r in made]
                if titles:
                    from .notify import send_text_to

                    send_text_to("physicist", "DoseTrack: report ready to sign",
                                 "Ready to review and sign in DoseTrack (Reports):\n" + "\n".join(titles))
            except Exception:
                logging.getLogger(__name__).exception("Report scheduler failed")
            time.sleep(3600)

    t = threading.Thread(target=loop, daemon=True, name="report-scheduler")
    t.start()
    return t
