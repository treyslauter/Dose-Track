"""Scanner utilization and staffing analytics (from dose-report timestamps).

* Volume: exams per day and per week, by scanner.
* When: exams by hour of day x weekday (average per week), to see peaks and quiet periods.
* Table time: from the first to the last irradiation event of an exam, plus a fixed allowance for
  positioning and turnover (DOSETRACK default 10 min for CT, 0 for fluoroscopy where the room time is
  the procedure). Utilization % = table time / staffed hours.
* Staffing: per shift (day 07-15, evening 15-23, night 23-07), exams, distinct operators named in the dose
  reports, and exams per operator. Operators are only as good as what the scanner writes in the RDSR.
These are operational estimates; RIS timestamps (begin/end exam) would be more exact.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import Study

TURNOVER_MIN = {"CT": 10.0, "XA": 0.0, "DX": 3.0}
SHIFTS = [("Day (07–15)", 7, 15), ("Evening (15–23)", 15, 23), ("Night (23–07)", 23, 7)]
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def shift_of(dt: datetime) -> str:
    h = dt.hour
    for name, a, b in SHIFTS:
        if (a < b and a <= h < b) or (a > b and (h >= a or h < b)):
            return name
    return SHIFTS[0][0]


def table_minutes(st: Study) -> float:
    times = [e.datetime_started for e in st.events if e.datetime_started]
    span = 0.0
    if len(times) >= 2:
        span = (max(times) - min(times)).total_seconds() / 60
        span = min(span, 240.0)  # ignore clock errors
    if st.modality == "XA" and st.fluoro_time_s and span == 0:
        span = st.fluoro_time_s / 60 * 3  # rough room time when the report has no event times
    return span + TURNOVER_MIN.get(st.modality, 5.0)


def report(session: Session, d1: date, d2: date, modality: str = "CT", device_id: int | None = None,
           open_hours: float = 24.0) -> dict:
    q = (select(Study).options(joinedload(Study.device), joinedload(Study.events))
         .where(Study.modality == modality, Study.study_datetime >= datetime.combine(d1, datetime.min.time()),
                Study.study_datetime < datetime.combine(d2 + timedelta(days=1), datetime.min.time())))
    if device_id:
        q = q.where(Study.device_id == device_id)
    studies = session.scalars(q).unique().all()
    days = (d2 - d1).days + 1
    weeks = max(days / 7, 1 / 7)
    heat = [[0.0] * 24 for _ in range(7)]
    by_dev: dict[str, dict] = defaultdict(lambda: {"n": 0, "minutes": 0.0, "days": set()})
    daily: Counter = Counter()
    shifts: dict[str, dict] = {name: {"n": 0, "ops": set(), "op_shifts": set(), "days": set()} for name, _, _ in SHIFTS}
    ops_known = 0
    for st in studies:
        dt = st.study_datetime
        heat[dt.weekday()][dt.hour] += 1
        dev = st.device.label if st.device else "?"
        d = by_dev[dev]
        d["n"] += 1
        d["minutes"] += table_minutes(st)
        d["days"].add(dt.date())
        daily[dt.date()] += 1
        sh = shift_of(dt)
        # a night shift starting at 23:00 belongs to that calendar day; early-morning hours to the day before
        shift_day = dt.date() - timedelta(days=1) if (sh.startswith("Night") and dt.hour < 7) else dt.date()
        s = shifts[sh]
        s["n"] += 1
        s["days"].add(shift_day)
        op = (st.operator or "").strip()
        if op:
            ops_known += 1
            s["ops"].add(op)
            s["op_shifts"].add((op, shift_day))
    heat = [[round(v / weeks, 2) for v in row] for row in heat]
    peak = max(((WEEKDAYS[i], h, heat[i][h]) for i in range(7) for h in range(24)), key=lambda x: x[2],
               default=None)
    devices = []
    for name, d in sorted(by_dev.items()):
        staffed = days * open_hours * 60
        devices.append({"name": name, "n": d["n"], "per_day": d["n"] / days, "active_days": len(d["days"]),
                        "minutes_per_exam": d["minutes"] / d["n"] if d["n"] else None,
                        "utilization": d["minutes"] / staffed * 100 if staffed else None})
    shift_rows = []
    for name, _, _ in SHIFTS:
        s = shifts[name]
        n_op_shifts = len(s["op_shifts"])
        shift_rows.append({"name": name, "n": s["n"], "per_shift": s["n"] / days,
                           "operators": len(s["ops"]),
                           "ops_per_shift": n_op_shifts / len(s["days"]) if s["days"] else None,
                           "exams_per_op_shift": s["n"] / n_op_shifts if n_op_shifts else None})
    trend_days = [d1 + timedelta(days=i) for i in range(days)]
    per_day = [daily.get(x, 0) for x in trend_days]
    return {"n": len(studies), "days": days, "heat": heat, "peak": peak, "devices": devices,
            "shifts": shift_rows, "operator_coverage": ops_known / len(studies) * 100 if studies else None,
            "trend": {"labels": [x.strftime("%d %b") for x in trend_days], "values": per_day,
                      "dates": [x.isoformat() for x in trend_days]},
            "median_per_day": statistics.median(per_day) if per_day else 0, "weekdays": WEEKDAYS}
