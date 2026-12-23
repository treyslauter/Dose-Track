"""Annual physics survey: displayed vs measured dose indices (v0.14).

The physicist enters the displayed and measured values from the survey for each test point:
  * fluoroscopy: air kerma at the reference point (Ka,r, mGy) and kerma-area product (KAP, Gy·cm²)
  * CT: CTDIvol (mGy), head and body phantoms

For each unit DoseTrack works out the correction factor (measured / displayed) and flags:
  * out of tolerance: Ka,r or KAP off by more than 35 % (IEC 60601-2-43 display accuracy, AAPM TG-190), or
    CTDIvol off by more than 20 % (ACR CT QC manual). Tolerances are editable on the Surveys page.
  * drift: the correction factor moved by more than 10 % since the previous survey
  * overdue: no survey in the last 12 months (warning from 11 months)

A fluoroscopy survey can be applied as the unit's Ka,r and KAP correction factors, which the skin dose maps use
(v0.7). Alert thresholds keep using the displayed values, as NCRP 168 defines them.
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AppSetting, Device, PhysicsSurvey

QUANTITIES = {"kar": ("Ka,r (reference point air kerma)", "mGy"), "kap": ("KAP (kerma-area product)", "Gy·cm²"),
              "ctdivol": ("CTDIvol", "mGy")}
DEFAULT_TOL = {"kar": 0.35, "kap": 0.35, "ctdivol": 0.20}
DRIFT = 0.10
OVERDUE_DAYS = 365
WARN_DAYS = 335


def tolerances(db: Session) -> dict:
    out = dict(DEFAULT_TOL)
    out["drift"] = DRIFT
    for k in list(out):
        row = db.get(AppSetting, f"survey_tol_{k}")
        if row and row.value:
            try:
                out[k] = float(row.value)
            except ValueError:
                pass
    return out


def parse_measurements(form) -> list[dict]:
    rows = []
    for i in range(20):
        q = (form.get(f"q_{i}") or "").strip()
        if not q:
            continue
        try:
            disp = float(form.get(f"disp_{i}") or "nan")
            meas = float(form.get(f"meas_{i}") or "nan")
        except ValueError:
            raise ValueError(f"Row {i + 1}: displayed and measured must be numbers")
        if q not in QUANTITIES:
            raise ValueError(f"Row {i + 1}: unknown quantity")
        if not (disp > 0 and meas > 0):
            raise ValueError(f"Row {i + 1}: displayed and measured must both be above zero")
        rows.append({"quantity": q, "label": (form.get(f"label_{i}") or "").strip()[:80], "displayed": disp,
                     "measured": meas})
    if not rows:
        raise ValueError("Enter at least one displayed / measured pair")
    return rows


def evaluate(db: Session, survey: PhysicsSurvey) -> dict:
    tol = tolerances(db)
    prev = db.scalars(select(PhysicsSurvey).where(PhysicsSurvey.device_id == survey.device_id,
                                                  PhysicsSurvey.survey_date < survey.survey_date,
                                                  PhysicsSurvey.id != (survey.id or -1))
                      .order_by(PhysicsSurvey.survey_date.desc())).first()
    per_q = {}
    for q in QUANTITIES:
        rs = [m for m in survey.measurements or [] if m["quantity"] == q]
        if not rs:
            continue
        ratios = [m["measured"] / m["displayed"] for m in rs]
        cf = round(statistics.median(ratios), 3)
        worst = max(ratios, key=lambda r: abs(r - 1))
        flags = []
        if abs(worst - 1) > tol[q]:
            flags.append(("out_of_tolerance", f"{QUANTITIES[q][0]} off by {100 * (worst - 1):+.0f} % "
                                              f"(tolerance ±{100 * tol[q]:.0f} %)"))
        pcf = ((prev.result or {}).get("per_q", {}).get(q, {}) or {}).get("factor") if prev else None
        if pcf:
            change = cf / pcf - 1
            if abs(change) > tol["drift"]:
                flags.append(("drift", f"{QUANTITIES[q][0]} correction factor changed {100 * change:+.0f} % since "
                                       f"{prev.survey_date:%Y-%m-%d} ({pcf:.3f} → {cf:.3f})"))
        per_q[q] = {"factor": cf, "worst_ratio": round(worst, 3), "n": len(rs), "previous_factor": pcf,
                    "flags": flags,
                    "points": [{"label": m["label"], "ratio": round(m["measured"] / m["displayed"], 3)} for m in rs]}
    status = ("out_of_tolerance" if any(f[0] == "out_of_tolerance" for v in per_q.values() for f in v["flags"])
              else "drift" if any(v["flags"] for v in per_q.values()) else "ok")
    return {"per_q": per_q, "status": status, "previous_id": prev.id if prev else None}


def apply_factors(survey: PhysicsSurvey) -> list[str]:
    d: Device = survey.device
    per = (survey.result or {}).get("per_q", {})
    done = []
    if "kar" in per:
        d.kar_correction = per["kar"]["factor"]
        done.append(f"Ka,r × {d.kar_correction:.3f}")
    if "kap" in per:
        d.kap_correction = per["kap"]["factor"]
        done.append(f"KAP × {d.kap_correction:.3f}")
    if done:
        d.calibration_date = survey.survey_date
        survey.applied = True
    return done


def unit_status(db: Session, today: date | None = None, device_ids: list[int] | None = None) -> list[dict]:
    """One row per CT / fluoroscopy unit: latest survey, flags, and whether a survey is due."""
    today = today or date.today()
    q = select(Device).where(Device.category.in_(("CT", "XA")), Device.active.is_(True))
    if device_ids is not None:
        q = q.where(Device.id.in_(device_ids or [-1]))
    out = []
    for d in db.scalars(q.order_by(Device.category, Device.id)):
        hist = db.scalars(select(PhysicsSurvey).where(PhysicsSurvey.device_id == d.id)
                          .order_by(PhysicsSurvey.survey_date)).all()
        last = hist[-1] if hist else None
        age = (today - last.survey_date).days if last else None
        due = "overdue" if (age is None or age > OVERDUE_DAYS) else ("due soon" if age > WARN_DAYS else "ok")
        flags = [f for v in ((last.result or {}).get("per_q", {}).values() if last else []) for f in v["flags"]]
        out.append({"device": d, "last": last, "age_days": age, "due": due, "flags": flags, "history": hist,
                    "next_due": (last.survey_date + timedelta(days=OVERDUE_DAYS)) if last else None})
    return out
