"""Fleet harmonisation and drift detection for CT.

Fleet grid
  For every standard protocol, each scanner's median dose, noise and patient size side by side, with the
  ratio to the fleet median (the median of the scanner medians, so a busy scanner doesn't set the reference).
  Flags: more than 20 % above or 17 % below the fleet (at least 5 exams). A size-normalised CTDIvol (the CTDIvol a 30 cm patient would have received,
  CTDIvol x f(d) / f(30 cm) with the AAPM 204/220 factors) removes differences in patient mix between sites,
  so a scanner that looks "high" only because it scans larger patients isn't flagged.

Drift detection (statistical process control)
  Weekly median per scanner x standard protocol x metric, plotted as an individuals control chart.
  Centre line and sigma come from a baseline (the weeks before the most recent 8, at least 6 weeks):
  centre = median of the weekly medians, sigma = mean moving range / 1.128 (Shewhart individuals chart).
  Western Electric rules flag a signal:
    * beyond_3sigma         one week beyond centre +/- 3 sigma
    * two_of_three_2sigma   2 of 3 consecutive weeks beyond 2 sigma on the same side
    * shift_8               8 consecutive weeks on the same side of the centre line (a sustained shift)
  Only weeks with at least 3 exams count, and a week with fewer exams than the baseline average gets wider
  limits (sigma x sqrt(average n / n)), because the median of a few exams varies more. Signals are stored once (per scanner, protocol, metric, rule, week)
  so they can be acknowledged, linked to a corrective action and notified once.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import Device, FleetSignal, ProtocolChange, ProtocolMapping, StandardProtocol, Study
from .ssde import conversion_factor

REF_DIAMETER_CM = 30.0
OUTLIER_HIGH, OUTLIER_LOW = 1.20, 0.83
MIN_CELL = 5
MIN_WEEK = 3
BASELINE_MIN_WEEKS = 6
RECENT_WEEKS = 8


def _ctdi_norm(st: Study) -> float | None:
    """CTDIvol scaled to a 30 cm (body) / 17 cm (head) patient: SSDE / f(reference diameter)."""
    if st.ctdivol_max_mgy is None or not st.wed_cm:
        return None
    head = (st.wed_source or "").endswith("head") or st.wed_cm < 21
    ref = 17.0 if head else REF_DIAMETER_CM
    phantom = "head" if head else "body"
    f_pat, f_ref = conversion_factor(st.wed_cm, phantom, head), conversion_factor(ref, phantom, head)
    if not f_pat or not f_ref:
        return None
    return st.ctdivol_max_mgy * f_pat / f_ref


@dataclass(frozen=True)
class FleetMetric:
    key: str
    label: str
    unit: str
    getter: object
    digits: int = 1


METRICS: dict[str, FleetMetric] = {m.key: m for m in [
    FleetMetric("ctdivol", "CTDIvol (highest series)", "mGy", lambda s: s.ctdivol_max_mgy),
    FleetMetric("ctdivol_norm", "CTDIvol at reference size", "mGy", _ctdi_norm),
    FleetMetric("dlp", "DLP", "mGy·cm", lambda s: s.dlp_total_mgycm, 0),
    FleetMetric("ssde", "SSDE (highest series)", "mGy", lambda s: s.ssde_max_mgy),
    FleetMetric("noise", "Global noise", "HU", lambda s: s.global_noise_hu),
    FleetMetric("size", "Patient diameter", "cm", lambda s: s.effective_diameter_cm or s.wed_cm),
]}


def _rows(session: Session, since: datetime, until: datetime | None = None, adults_only: bool = True):
    q = (select(Study, StandardProtocol)
         .join(ProtocolMapping, Study.protocol_mapping_id == ProtocolMapping.id)
         .join(StandardProtocol, ProtocolMapping.standard_protocol_id == StandardProtocol.id)
         .options(joinedload(Study.device))
         .where(Study.modality == "CT", Study.study_datetime >= since,
                ProtocolMapping.status.in_(("approved", "auto"))))
    if until:
        q = q.where(Study.study_datetime < until)
    out = []
    for st, sp in session.execute(q).all():
        if adults_only and st.patient_age_years is not None and st.patient_age_years < 18:
            continue
        out.append((st, sp))
    return out


def fleet_grid(session: Session, days: int = 180, metric: str = "ctdivol_norm", adults_only: bool = True) -> dict:
    m = METRICS.get(metric) or METRICS["ctdivol_norm"]
    since = datetime.now() - timedelta(days=days)
    cells: dict[tuple[int, int], list[float]] = defaultdict(list)
    counts: dict[tuple[int, int], int] = defaultdict(int)
    protos: dict[int, StandardProtocol] = {}
    devices: dict[int, Device] = {}
    for st, sp in _rows(session, since, adults_only=adults_only):
        protos[sp.id] = sp
        devices[st.device_id] = st.device
        counts[(sp.id, st.device_id)] += 1
        v = m.getter(st)
        if v is not None:
            cells[(sp.id, st.device_id)].append(v)
    dev_list = sorted(devices.values(), key=lambda d: d.label)
    rows = []
    n_flags = 0
    for sp in sorted(protos.values(), key=lambda p: p.name):
        # fleet reference: median of the scanner medians (each scanner counts once, whatever its volume)
        dev_meds = [statistics.median(cells[(sp.id, d.id)]) for d in dev_list
                    if len(cells.get((sp.id, d.id), [])) >= MIN_CELL]
        if not dev_meds:
            dev_meds = [statistics.median(cells[(sp.id, d.id)]) for d in dev_list if cells.get((sp.id, d.id))]
        fleet_med = statistics.median(dev_meds) if dev_meds else None
        meds = []
        out_cells = []
        for d in dev_list:
            vals = cells.get((sp.id, d.id), [])
            n = counts.get((sp.id, d.id), 0)
            med = statistics.median(vals) if vals else None
            ratio = med / fleet_med if med is not None and fleet_med else None
            flag = None
            if ratio is not None and len(vals) >= MIN_CELL:
                flag = "high" if ratio > OUTLIER_HIGH else "low" if ratio < OUTLIER_LOW else None
                meds.append(med)
            n_flags += flag is not None
            out_cells.append({"device_id": d.id, "n": n, "n_vals": len(vals), "median": med, "ratio": ratio,
                              "flag": flag})
        spread = (max(meds) / min(meds)) if len(meds) >= 2 and min(meds) > 0 else None
        if sum(c["n"] for c in out_cells) == 0:
            continue
        rows.append({"sp": sp, "fleet_median": fleet_med, "cells": out_cells, "spread": spread,
                     "n": sum(c["n"] for c in out_cells)})
    rows.sort(key=lambda r: -(r["spread"] or 0))
    return {"metric": m, "devices": dev_list, "rows": rows, "days": days, "flags": n_flags}


# ----------------------------------------------------------------------------- SPC


def _week(d: datetime | date) -> date:
    d = d.date() if isinstance(d, datetime) else d
    return d - timedelta(days=d.weekday())


def weekly_series(session: Session, device_id: int, sp_id: int, metric: str, weeks: int = 52) -> list[dict]:
    m = METRICS[metric]
    since = datetime.combine(_week(date.today()) - timedelta(weeks=weeks - 1), datetime.min.time())
    q = (select(Study).join(ProtocolMapping, Study.protocol_mapping_id == ProtocolMapping.id)
         .where(Study.modality == "CT", Study.device_id == device_id, Study.study_datetime >= since,
                ProtocolMapping.standard_protocol_id == sp_id, ProtocolMapping.status.in_(("approved", "auto"))))
    buckets: dict[date, list[float]] = defaultdict(list)
    for st in session.scalars(q):
        if st.patient_age_years is not None and st.patient_age_years < 18:
            continue
        v = m.getter(st)
        if v is not None:
            buckets[_week(st.study_datetime)].append(v)
    return [{"week": w, "median": statistics.median(v), "n": len(v)}
            for w, v in sorted(buckets.items()) if len(v) >= MIN_WEEK]


def control_chart(series: list[dict]) -> dict | None:
    """Centre line, sigma and rule violations for a weekly series (see module docstring)."""
    if len(series) < BASELINE_MIN_WEEKS + 1:
        return None
    base = series[:-RECENT_WEEKS] if len(series) - RECENT_WEEKS >= BASELINE_MIN_WEEKS else series[:BASELINE_MIN_WEEKS]
    vals = [p["median"] for p in base]
    centre = statistics.median(vals)
    mr = [abs(a - b) for a, b in zip(vals[1:], vals[:-1])]
    sigma = (statistics.mean(mr) / 1.128) if mr else 0.0
    sigma = max(sigma, abs(centre) * 0.02, 1e-6)  # floor: 2 % of the centre line
    n_bar = statistics.mean(p["n"] for p in base)
    points = []
    for p in series:
        # weeks with fewer exams than usual have a noisier median: widen their limits by sqrt(n_bar / n)
        s_eff = sigma * max(1.0, (n_bar / p["n"]) ** 0.5)
        z = (p["median"] - centre) / s_eff
        points.append({**p, "z": z, "rules": []})
    for i, p in enumerate(points):
        if abs(p["z"]) > 3:
            p["rules"].append("beyond_3sigma")
        if i >= 2:
            w = points[i - 2:i + 1]
            for sign in (1, -1):
                if sum(1 for q in w if q["z"] * sign > 2) >= 2 and p["z"] * sign > 2:
                    p["rules"].append("two_of_three_2sigma")
        if i >= 7:
            w = points[i - 7:i + 1]
            if all(q["z"] > 0 for q in w) or all(q["z"] < 0 for q in w):
                if not any("shift_8" in q["rules"] for q in points[i - 7:i]):
                    p["rules"].append("shift_8")
    return {"centre": centre, "sigma": sigma, "ucl": centre + 3 * sigma, "lcl": max(centre - 3 * sigma, 0),
            "points": points, "baseline_weeks": len(base)}


RULE_LABELS = {
    "beyond_3sigma": "Beyond 3σ (single-week jump)",
    "two_of_three_2sigma": "2 of 3 weeks beyond 2σ",
    "shift_8": "8 weeks on one side (sustained shift)",
}

DRIFT_METRICS = ("ctdivol_norm", "ctdivol", "noise")


def scan_signals(session: Session, weeks: int = 26, metrics: tuple[str, ...] = DRIFT_METRICS,
                 recent_weeks: int = 4) -> list[FleetSignal]:
    """Check every scanner x protocol pair and store new signals from the last few weeks."""
    since = datetime.now() - timedelta(weeks=weeks)
    pairs = {(st.device_id, sp.id) for st, sp in _rows(session, since)}
    cutoff = _week(date.today()) - timedelta(weeks=recent_weeks - 1)
    existing = {(s.device_id, s.standard_protocol_id, s.metric, s.rule, s.week_start)
                for s in session.scalars(select(FleetSignal))}
    new = []
    for dev, sp in sorted(pairs):
        for metric in metrics:
            cc = control_chart(weekly_series(session, dev, sp, metric, weeks))
            if not cc:
                continue
            for p in cc["points"]:
                if p["week"] < cutoff:
                    continue
                for rule in p["rules"]:
                    key = (dev, sp, metric, rule, p["week"])
                    if key in existing:
                        continue
                    sig = FleetSignal(device_id=dev, standard_protocol_id=sp, metric=metric, rule=rule,
                                      week_start=p["week"], value=round(p["median"], 2),
                                      center=round(cc["centre"], 2), sigma=round(cc["sigma"], 3),
                                      direction="up" if p["z"] > 0 else "down")
                    session.add(sig)
                    existing.add(key)
                    new.append(sig)
    session.flush()
    return new


def chart_data(session: Session, device_id: int, sp_id: int, metric: str, weeks: int = 52) -> dict | None:
    series = weekly_series(session, device_id, sp_id, metric, weeks)
    cc = control_chart(series)
    changes = session.scalars(select(ProtocolChange).where(
        ProtocolChange.changed_on >= date.today() - timedelta(weeks=weeks),
        (ProtocolChange.device_id == device_id) | (ProtocolChange.device_id.is_(None)),
        (ProtocolChange.standard_protocol_id == sp_id) | (ProtocolChange.standard_protocol_id.is_(None)),
    ).order_by(ProtocolChange.changed_on)).all()
    return {"series": series, "cc": cc, "changes": changes, "metric": METRICS[metric]}


def notify_signals(signals: list[FleetSignal]) -> int:
    """Send new drift signals through the alert notification channels (no patient data involved)."""
    from .config import get_settings
    from .notify import send_text

    base = get_settings().base_url.rstrip("/")
    lines = []
    for sig in signals:
        if sig.notified:
            continue
        m = METRICS[sig.metric]
        lines.append(f"- {sig.device.label if sig.device else sig.device_id} · "
                     f"{sig.standard_protocol.name if sig.standard_protocol else sig.standard_protocol_id}: "
                     f"{m.label} {'rose' if sig.direction == 'up' else 'fell'} to {sig.value:g} {m.unit} "
                     f"(usual {sig.center:g}) in the week of {sig.week_start} ({RULE_LABELS.get(sig.rule, sig.rule)})")
    if not lines:
        return 0
    body = "CT protocol drift found by DoseTrack:\n\n" + "\n".join(lines) + f"\n\nReview: {base}/fleet/drift\n"
    if send_text(f"[DoseTrack] {len(lines)} CT protocol drift signal(s)", body):
        for sig in signals:
            sig.notified = True
    return len(lines)


def run_drift_check() -> dict:
    from .db import session_scope

    from .library import refresh

    with session_scope() as s:
        refresh(s)
        new = scan_signals(s)
        sent = notify_signals(new)
        return {"new": len(new), "notified": sent}


def start_drift_checker():
    """Daily background drift check (DOSETRACK_DRIFT_CHECK_HOURS, 0 = off)."""
    import logging
    import threading
    import time

    from .config import get_settings

    hours = get_settings().drift_check_hours
    if hours <= 0:
        return None

    def loop():
        time.sleep(120)
        while True:
            try:
                r = run_drift_check()
                if r["new"]:
                    logging.getLogger(__name__).warning("Drift check: %s new signal(s)", r["new"])
            except Exception:
                logging.getLogger(__name__).exception("Drift check failed")
            time.sleep(hours * 3600)

    t = threading.Thread(target=loop, daemon=True, name="drift-checker")
    t.start()
    return t
