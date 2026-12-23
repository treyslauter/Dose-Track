"""Optional de-identified monthly summary: aggregate numbers only, for an outside physicist's oversight.

No patient-level rows, no names, no IDs, no dates finer than the month. Counts below
DOSETRACK_SUMMARY_MIN_CELL (default 11, the CMS small-cell rule) are shown as "<11"; medians and
percentiles need at least 5 exams. The site downloads it (System → Health or `dosetrack summary-export`),
reviews it and sends it if it wants to. DoseTrack never sends it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import statistics
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from . import __version__
from .config import get_settings

MIN_STATS = 5
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def month_bounds(month: str | None) -> tuple[date, date]:
    """'2026-11' -> (2026-11-01, 2026-11-30). Default: the previous calendar month."""
    if month:
        y, m = (int(x) for x in month.split("-")[:2])
        start = date(y, m, 1)
    else:
        first = date.today().replace(day=1)
        start = (first - timedelta(days=1)).replace(day=1)
    end = (start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    return start, end


def _cell(n: int, k: int):
    return n if (n == 0 or n >= k) else f"<{k}"


def _q(vals, p):
    v = sorted(x for x in vals if x is not None)
    if len(v) < MIN_STATS:
        return None
    if p == 50:
        return round(statistics.median(v), 2)
    i = (len(v) - 1) * p / 100
    lo, hi = int(i), min(int(i) + 1, len(v) - 1)
    return round(v[lo] + (v[hi] - v[lo]) * (i - lo), 2)


def build_summary(db: Session, month: str | None = None, pseudonymize_sites: bool = False) -> tuple[bytes, dict]:
    from . import ecqm
    from .anatomy import centering_flag
    from .models import Alert, FleetSignal, HealthState, ProtocolMapping, SelfTestRun, Study

    k = get_settings().summary_min_cell
    start, end = month_bounds(month)
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(end + timedelta(days=1), datetime.min.time())
    studies = list(db.scalars(select(Study).options(
        joinedload(Study.device), joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
        .where(Study.study_datetime >= t0, Study.study_datetime < t1)).unique())

    names: dict[str, str] = {}

    def dev(d):
        lab = d.label if d else "?"
        if not pseudonymize_sites:
            return lab
        return names.setdefault(lab, f"Scanner {chr(65 + len(names))}" if len(names) < 26 else f"Scanner {len(names)}")

    # exams per scanner
    per_dev = defaultdict(lambda: defaultdict(int))
    for st in studies:
        per_dev[dev(st.device)][st.modality] += 1
    exams = [{"scanner": d, **{m: _cell(n, k) for m, n in sorted(c.items())}} for d, c in sorted(per_dev.items())]

    # CT by standard protocol (adults)
    ct = defaultdict(list)
    fl = defaultdict(list)
    for st in studies:
        sp = st.standard_protocol
        if st.modality == "CT" and (st.patient_age_years or 0) >= 18 and sp:
            ct[sp].append(st)
        elif st.modality in ("XA", "DX") and sp:
            fl[sp].append(st)
    ct_rows = []
    for sp, ss in sorted(ct.items(), key=lambda kv: -len(kv[1])):
        c50 = _q([s.ctdivol_max_mgy for s in ss], 50)
        c75 = _q([s.ctdivol_max_mgy for s in ss], 75)
        ct_rows.append({"protocol": sp.name, "exams": _cell(len(ss), k), "ctdivol_median": c50, "ctdivol_p75": c75,
                        "dlp_median": _q([s.dlp_total_mgycm for s in ss], 50),
                        "dlp_p75": _q([s.dlp_total_mgycm for s in ss], 75),
                        "ssde_median": _q([s.ssde_max_mgy for s in ss], 50),
                        "noise_median_hu": _q([s.global_noise_hu for s in ss], 50),
                        "drl_ctdivol": sp.drl_ctdivol_mgy, "drl_dlp": sp.drl_dlp_mgycm,
                        "p75_over_drl": round(c75 / sp.drl_ctdivol_mgy, 2) if (c75 and sp.drl_ctdivol_mgy) else None})
    fl_rows = []
    for sp, ss in sorted(fl.items(), key=lambda kv: -len(kv[1])):
        fl_rows.append({"protocol": sp.name, "exams": _cell(len(ss), k),
                        "kar_median_gy": _q([s.rp_dose_total_gy for s in ss], 50),
                        "kar_p75_gy": _q([s.rp_dose_total_gy for s in ss], 75),
                        "kap_median_gycm2": _q([s.dap_total_gycm2 for s in ss], 50),
                        "fluoro_time_median_min": _q([(s.fluoro_time_s or 0) / 60 for s in ss if s.fluoro_time_s], 50),
                        "kar_over_5gy": _cell(sum((s.rp_dose_total_gy or 0) >= 5 for s in ss), k),
                        "psd_over_3gy": _cell(sum((s.psd_gy or 0) >= 3 for s in ss), k),
                        "drl_kar_gy": sp.drl_kar_gy, "drl_kap_gycm2": sp.drl_kap_gycm2})

    # alerts raised in the month
    by_rule = defaultdict(list)
    for a in db.scalars(select(Alert).options(joinedload(Alert.rule))
                        .where(Alert.created_at >= t0, Alert.created_at < t1)):
        by_rule[(a.rule.name if a.rule else a.metric, a.severity)].append(a)
    alert_rows = []
    for (rule, sev), al in sorted(by_rule.items(), key=lambda kv: -len(kv[1])):
        hrs = [(a.acknowledged_at - a.created_at).total_seconds() / 3600 for a in al
               if a.acknowledged_at and a.created_at]
        fu = [a for a in al if a.requires_followup]
        alert_rows.append({"rule": rule, "severity": sev, "raised": _cell(len(al), k),
                           "acknowledged_pct": round(100 * sum(a.status != "open" for a in al) / len(al)),
                           "median_hours_to_acknowledge": _q(hrs, 50),
                           "followup_required": _cell(len(fu), k),
                           "followup_completed": _cell(sum(a.followup_completed for a in fu), k),
                           "with_tech_reason": _cell(sum(bool(a.reason_code) for a in al), k)})

    drift = [{"scanner": dev(f.device), "protocol": f.standard_protocol.name if f.standard_protocol else "?",
              "metric": f.metric, "rule": f.rule, "direction": f.direction, "week": f.week_start.isoformat(),
              "value": round(f.value, 2), "centre": round(f.center, 2), "status": f.status}
             for f in db.scalars(select(FleetSignal).options(joinedload(FleetSignal.device),
                                                             joinedload(FleetSignal.standard_protocol))
                                 .where(FleetSignal.week_start >= start, FleetSignal.week_start <= end))]

    cms = ecqm.report(db, start, end)
    db.rollback()  # report() refreshes categories in the session; the export must not change the database
    cms_out = {"denominator": _cell(cms["den"], k), "numerator": _cell(cms["num"], k),
               "rate_pct": round(cms["rate"], 1) if cms["rate"] is not None and cms["den"] >= k else None,
               "categories": [{"category": r["name"], "denominator": _cell(r["den"], k),
                               "numerator": _cell(r["num"], k)} for r in cms["rows"]]}

    cent = defaultdict(lambda: [0, 0])
    for st in studies:
        if st.modality == "CT" and st.centering and st.centering.get("radial_cm") is not None:
            c = cent[dev(st.device)]
            c[0] += 1
            c[1] += centering_flag(st) is not None
    centering = [{"scanner": d, "measured": _cell(n, k), "off_centre_2cm_pct": round(100 * off / n) if n >= k else None}
                 for d, (n, off) in sorted(cent.items())]

    health = [{"check": h.name, "status": h.status} for h in db.scalars(select(HealthState).order_by(HealthState.name))]
    st_run = db.scalars(select(SelfTestRun).order_by(SelfTestRun.id.desc()).limit(1)).first()

    summary = {
        "product": "DoseTrack", "version": __version__, "month": start.strftime("%Y-%m"),
        "rules": {"small_cell": f"counts from 1 to {k - 1} shown as <{k}",
                  "statistics": f"medians and percentiles need at least {MIN_STATS} exams",
                  "adults_only_for_ct_protocols": True, "scanners_pseudonymised": pseudonymize_sites},
        "exams_total": _cell(len(studies), k),
        "alerts_total": _cell(sum(len(v) for v in by_rule.values()), k),
        "exams_by_scanner": exams, "ct_protocols": ct_rows, "fluoro_protocols": fl_rows, "alerts": alert_rows,
        "drift_signals": drift, "cms1074_estimate": cms_out, "ct_centering": centering, "health": health,
        "selftest": {"version": st_run.version, "passed": st_run.passed} if st_run else None,
    }

    def tocsv(rows):
        if not rows:
            return b""
        buf = io.StringIO()
        fields = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(buf, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
        return buf.getvalue().encode()

    files = [("summary.json", json.dumps(summary, indent=2, default=str).encode())]
    for key in ("exams_by_scanner", "ct_protocols", "fluoro_protocols", "alerts", "drift_signals", "ct_centering"):
        if summary[key]:
            files.append((f"{key}.csv", tocsv(summary[key])))
    manifest = {"product": "DoseTrack", "version": __version__, "month": summary["month"],
                "contains": "Aggregate statistics only: no patient-level rows, names, IDs or exact dates.",
                "rules": summary["rules"],
                "files": [{"name": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest()} for n, d in files]}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for n, d in [("MANIFEST.json", json.dumps(manifest, indent=2).encode())] + files:
            zi = zipfile.ZipInfo(f"dosetrack-summary-{summary['month']}/{n}", date_time=ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, d)
    return out.getvalue(), summary
