"""Weekly personal scorecard for technologists (v0.14), meant for coaching.

Each technologist sees their own week next to the department's. There is no league table, no ranking and no
combined score. The page points out what went well and offers one thing to try. Physicists can open any
technologist's card for a coaching conversation; the cards are listed by name only.

Metrics (Monday to Sunday, from the dose reports; at least MIN_N exams are needed before a percentage is shown):
  * CT centring: share of CT exams with the patient within 2 cm of isocentre (from the axial slices, v0.8).
  * Protocol adherence: share of exams run with a protocol that maps to a standard exam, with no
    "wrong protocol" reason given.
  * At or below reference level: share of CT exams whose CTDIvol is at or below the standard protocol's
    reference level (DRL or local reference), where one is set.
  * Possible repeats: share of single-phase CT exams with the same series run twice (an estimate from the
    series names; multiphase and CTA protocols are skipped), plus any exam with a "repeat" reason.
  * Reasons given within 24 h: share of the technologist's alerts with a reason given within a day.
  * Fluoroscopy time vs department: median of (fluoro time / department median for the same standard
    procedure). 1.00 = typical.

The technologist is matched to the Operator name the scanner writes in the dose report. Names are compared as
sets of words, so "SMITH^JANE" matches "Jane Smith". Extra spellings go in the user's operator_names.
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import Alert, ProtocolMapping, Study, User

MIN_N = 5
WEEKS = 8
MULTIPHASE_TAGS = {"CTA", "PERFUSION", "CARDIAC", "MULTIPHASE", "DUAL", "TRIPLE"}
PHASE_WORDS = re.compile(r"arter|venous|portal|delay|phase|late|early|nephro|excret|pre[- ]?contrast|post|bolus|"
                         r"test|monitor|insp|exp|prone|supine|dual|recon", re.I)

METRICS = [
    # key, label, unit, higher_is_better, tip when below the department
    ("centering_pct", "CT centring within 2 cm", "%", True,
     "Before each scan, check the table height on the lateral scout so the patient's middle sits at the "
     "isocentre line. Off-centre patients get more dose to the skin and noisier images."),
    ("adherence_pct", "Protocol adherence", "%", True,
     "Pick the protocol that matches the order from the standard list. If none fits, tell the physicist, "
     "so a protocol can be added."),
    ("within_ref_pct", "At or below reference level", "%", True,
     "Look at the CTDIvol on the dose screen before you scan. If it is much higher than usual for the "
     "exam, check the scan range, the patient's centring and the protocol."),
    ("repeat_pct", "Possible repeats", "%", False,
     "Most repeats come from motion and positioning. Coach breath-holds before the scout, and check the "
     "range on the scout before the scan."),
    ("reason_pct", "Alert reasons given within 24 h", "%", True,
     "When an alert appears on your scanner page, tap the reason while you still remember the exam. It "
     "saves the physicist a phone call."),
    ("fluoro_ratio", "Fluoroscopy time vs department", "× typical", False,
     "Use last-image hold and pulsed fluoroscopy where possible, and agree with the physician which runs "
     "can be stored from fluoroscopy instead."),
]
METRIC_KEYS = [m[0] for m in METRICS]


def _norm_words(name: str | None) -> frozenset[str]:
    if not name:
        return frozenset()
    s = re.sub(r"[\^,.;:/\\_-]", " ", name.upper())
    return frozenset(w for w in s.split() if len(w) > 1 and w not in {"DR", "MR", "MS", "MRS", "RT", "CT", "RTR"})


def user_aliases(user: User) -> list[frozenset[str]]:
    out = [_norm_words(n) for n in (user.operator_names or [])]
    out += [_norm_words(user.full_name), _norm_words(user.username)]
    return [a for a in out if a]


def matches(user: User, operator: str | None) -> bool:
    op = _norm_words(operator)
    return bool(op) and any(a <= op or op <= a for a in user_aliases(user))


def week_start(d: datetime | date) -> date:
    d = d.date() if isinstance(d, datetime) else d
    return d - timedelta(days=d.weekday())


def has_repeat(st: Study) -> bool:
    """Same CT series (by name) run twice in a single-phase exam: a likely repeat. An estimate."""
    if st.modality != "CT":
        return False
    sp = st.standard_protocol
    if sp is not None and (sp.contrast == "with_without" or MULTIPHASE_TAGS & set(sp.tags or [])):
        return False
    seen = defaultdict(int)
    for e in st.events:
        if e.is_monitoring or not e.ctdivol_mgy or e.ctdivol_mgy < 0.5:
            continue
        if "constant angle" in (e.ct_acquisition_type or "").lower():
            continue
        name = (e.protocol or "").strip().lower()
        if not name or PHASE_WORDS.search(name):
            continue
        seen[name] += 1
    return any(n >= 2 for n in seen.values())


def _pct(flags: list[bool]) -> float | None:
    return round(100.0 * sum(flags) / len(flags), 1) if len(flags) >= MIN_N else None


def _studies(db: Session, since: datetime, until: datetime, device_ids: list[int] | None = None) -> list[Study]:
    q = (select(Study).options(joinedload(Study.events), joinedload(Study.alerts),
                               joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
         .where(Study.study_datetime >= since, Study.study_datetime < until))
    if device_ids is not None:
        q = q.where(Study.device_id.in_(device_ids or [-1]))
    return list(db.scalars(q).unique())


def _fluoro_medians(studies: list[Study]) -> dict[int, float]:
    by = defaultdict(list)
    for st in studies:
        sp = st.standard_protocol
        if st.modality == "XA" and sp and st.fluoro_time_s:
            by[sp.id].append(st.fluoro_time_s)
    return {k: statistics.median(v) for k, v in by.items() if len(v) >= 3}


def metrics_for(studies: list[Study], fl_med: dict[int, float]) -> dict:
    ct = [s for s in studies if s.modality == "CT"]
    cent = [s for s in ct if (s.centering or {}).get("vertical_cm") is not None]
    from .anatomy import centering_flag

    out: dict = {"exams": len(studies), "ct": len(ct), "xa": sum(s.modality == "XA" for s in studies)}
    out["centering_pct"] = _pct([centering_flag(s) is None for s in cent])
    out["adherence_pct"] = _pct([s.standard_protocol is not None
                                 and not any(a.reason_code == "wrong_protocol" for a in s.alerts) for s in studies])
    ref = [s for s in ct if s.standard_protocol and s.standard_protocol.drl_ctdivol_mgy and s.ctdivol_max_mgy]
    out["within_ref_pct"] = _pct([s.ctdivol_max_mgy <= s.standard_protocol.drl_ctdivol_mgy for s in ref])
    out["repeat_pct"] = _pct([has_repeat(s) or any((a.reason_code or "").startswith("repeat") for a in s.alerts)
                              for s in ct])
    al = [a for s in studies for a in s.alerts if a.group_id is None]
    out["reason_pct"] = _pct([bool(a.reason_at and a.reason_at - s_dt(a) <= timedelta(hours=24)) for a in al])
    ratios = [s.fluoro_time_s / fl_med[s.standard_protocol.id] for s in studies
              if s.modality == "XA" and s.fluoro_time_s and s.standard_protocol and s.standard_protocol.id in fl_med]
    out["fluoro_ratio"] = round(statistics.median(ratios), 2) if len(ratios) >= MIN_N else None
    out["n"] = {"centering_pct": len(cent), "adherence_pct": len(studies), "within_ref_pct": len(ref),
                "repeat_pct": len(ct), "reason_pct": len(al), "fluoro_ratio": len(ratios)}
    return out


def s_dt(a: Alert) -> datetime:
    return a.study.study_datetime if a.study is not None else a.created_at


def operators(db: Session, days: int = 56) -> list[tuple[str, int]]:
    """Operator names seen in the dose reports recently, alphabetical, with exam counts (no ranking)."""
    since = datetime.now() - timedelta(days=days)
    counts = defaultdict(int)
    for (op,) in db.execute(select(Study.operator).where(Study.study_datetime >= since, Study.operator.is_not(None))):
        if op and op.strip():
            counts[op.strip()] += 1
    return sorted(counts.items(), key=lambda kv: kv[0].lower())


def scorecard(db: Session, *, user: User | None = None, operator: str | None = None,
              week: date | None = None) -> dict:
    """One technologist's week, with the department's week and an 8-week trend of both."""
    wk = week_start(week or (date.today() - timedelta(days=7)))
    start = wk - timedelta(weeks=WEEKS - 1)
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(wk + timedelta(days=7), datetime.min.time())
    allst = _studies(db, t0, t1)

    def mine(s: Study) -> bool:
        if user is not None:
            return matches(user, s.operator)
        return bool(operator) and (s.operator or "").strip() == operator

    weeks = [start + timedelta(weeks=i) for i in range(WEEKS)]
    by_week = defaultdict(list)
    for s in allst:
        by_week[week_start(s.study_datetime)].append(s)
    trend = []
    for w in weeks:
        dept = by_week.get(w, [])
        fl = _fluoro_medians(dept)
        trend.append({"week": w.isoformat(), "me": metrics_for([s for s in dept if mine(s)], fl),
                      "dept": metrics_for(dept, fl)})
    cur = trend[-1]
    me, dept = cur["me"], cur["dept"]
    went_well, to_try = [], None
    gaps = []
    for key, label, unit, higher, tip in METRICS:
        a, b = me.get(key), dept.get(key)
        if a is None or b is None:
            continue
        better = a >= b if higher else a <= b
        if better:
            went_well.append(f"{label}: {a:g} {unit} (department {b:g} {unit}).")
        else:
            rel = (b - a) / max(abs(b), 1e-6) if higher else (a - b) / max(abs(b), 1e-6)
            gaps.append((rel, key, label, unit, a, b, tip))
    # improvement against the technologist's own previous weeks also counts as "went well"
    for key, label, unit, higher, _tip in METRICS:
        prev = [t["me"].get(key) for t in trend[:-1] if t["me"].get(key) is not None]
        a = me.get(key)
        if a is not None and len(prev) >= 3:
            base = statistics.median(prev)
            if (higher and a > base * 1.05) or (not higher and a < base * 0.95):
                went_well.append(f"{label} improved on your recent weeks ({base:g} → {a:g} {unit}).")
    if gaps:
        gaps.sort(reverse=True)
        _r, key, label, unit, a, b, tip = gaps[0]
        to_try = {"key": key, "label": label, "you": a, "dept": b, "unit": unit, "tip": tip}
    return {"week": wk, "week_end": wk + timedelta(days=6), "me": me, "dept": dept, "trend": trend,
            "went_well": went_well, "to_try": to_try, "metrics": METRICS, "min_n": MIN_N,
            "matched": any(t["me"]["exams"] for t in trend)}
