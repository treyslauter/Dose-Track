"""Plausibility checks on values read from dose reports (v0.15).

A new scanner can send a value under the wrong unit or a vendor quirk can shift a decimal. DoseTrack never drops or
changes a value it received: it keeps it, and flags the study so a physicist sees the problem on the study page,
the System > Scanner data page and the health check. Where a value would be typical after a common unit slip
(x1000, x10 000 for Gy.m2 vs Gy.cm2, mm vs cm) the message says so.

Limits are deliberately wide: they catch impossible values, not unusual ones (alert rules cover unusual).
"""

from __future__ import annotations

# field -> (low, high, label, unit). Values outside [low, high] are flagged. Low limits are exclusive of 0 where
# zero is impossible for a real exposure.
EVENT_LIMITS = {
    "ctdivol_mgy": (0, 1000, "CTDIvol", "mGy"),  # brain perfusion series reach a few hundred mGy
    "dlp_mgycm": (0, 20000, "DLP", "mGy·cm"),
    "kvp": (40, 150, "kVp", "kV"),
    "tube_current_ma": (0.01, 2000, "Tube current", "mA"),
    "pitch": (0.01, 3.6, "Pitch", ""),
    "scanning_length_mm": (0, 2500, "Scan length", "mm"),
    "total_collimation_mm": (0.3, 200, "Total collimation", "mm"),
    "wed_cm": (4, 75, "Patient size (WED)", "cm"),
    "dap_gycm2": (0, 1000, "KAP", "Gy·cm²"),
    "rp_dose_gy": (0, 25, "Ka,r", "Gy"),
    "pulse_rate": (0, 60, "Pulse rate", "pulse/s"),
    "source_detector_mm": (300, 2000, "Source-detector distance", "mm"),
    "field_area_cm2": (0, 3000, "Field area", "cm²"),
    "exposure_time_s": (0, 3600, "Exposure time", "s"),
}
STUDY_LIMITS = {
    "dlp_total_mgycm": (0, 50000, "Total DLP", "mGy·cm"),
    "dap_total_gycm2": (0, 5000, "Total KAP", "Gy·cm²"),
    "rp_dose_total_gy": (0, 50, "Total Ka,r", "Gy"),
    "fluoro_time_s": (0, 6 * 3600, "Fluoroscopy time", "s"),
    "age_years": (0, 120, "Patient age", "years"),
    "weight_kg": (0.3, 350, "Patient weight", "kg"),
    "height_m": (0.3, 2.5, "Patient height", "m"),
}
# common unit slips: factor the value is too large by, and what it usually means
SLIPS = [(1e4, "reported in Gy·cm² but labelled Gy·m² (or similar)"), (1e3, "a milli/micro unit mix-up"),
         (100, "cm vs m or cGy vs Gy"), (10, "mm vs cm")]


def _fmt(v: float) -> str:
    return f"{v:.4g}"


def _check(value, limits, field, issues, where: dict) -> None:
    if value is None or field not in limits:
        return
    lo, hi, label, unit = limits[field]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return
    if v < 0:
        issues.append({**where, "field": field, "value": v, "kind": "negative",
                       "msg": f"{label} is negative ({_fmt(v)} {unit})".strip()})
        return
    if lo <= v <= hi or (v == 0 and lo == 0):
        return
    hint = ""
    if v > hi:
        for f, why in SLIPS:
            if lo <= v / f <= hi and v / f > 0:
                hint = f"; {_fmt(v / f)} {unit} would be plausible: possibly {why}"
                break
    elif v < lo and v > 0:
        for f, why in SLIPS:
            if lo <= v * f <= hi:
                hint = f"; {_fmt(v * f)} {unit} would be plausible: possibly {why}"
                break
    issues.append({**where, "field": field, "value": v, "kind": "out_of_range",
                   "msg": f"{label} {_fmt(v)} {unit} is outside the plausible range {lo}–{hi} {unit}{hint}".strip()})


def check_report(rep) -> list[dict]:
    """Issues for one ParsedReport: [{field, value, kind, msg, event_uid?}]."""
    issues: list[dict] = []
    for f in STUDY_LIMITS:
        _check(getattr(rep, f, None), STUDY_LIMITS, f, issues, {"level": "study"})
    for e in rep.events:
        where = {"level": "event", "event_uid": e.event_uid}
        for f in EVENT_LIMITS:
            _check(getattr(e, f, None), EVENT_LIMITS, f, issues, where)
        # CT: DLP should be about CTDIvol x scan length (helical/sequential; not for stationary/localizer)
        typ = (e.ct_acquisition_type or "").lower()
        if (e.ctdivol_mgy and e.dlp_mgycm and e.scanning_length_mm and e.ctdivol_mgy > 0.5
                and e.scanning_length_mm >= 50 and ("spiral" in typ or "helical" in typ)):
            expect = e.ctdivol_mgy * e.scanning_length_mm / 10
            r = e.dlp_mgycm / expect if expect else None
            if r is not None and not (0.33 <= r <= 3):
                issues.append({**where, "field": "dlp_mgycm", "value": e.dlp_mgycm, "kind": "inconsistent",
                               "msg": f"DLP {_fmt(e.dlp_mgycm)} mGy·cm is {r:.2g}× CTDIvol × scan length "
                                      f"({_fmt(expect)} mGy·cm): check the length or DLP unit"})
    # projection: reported total vs sum of events
    ev_kap = [e.dap_gycm2 for e in rep.events if e.dap_gycm2 is not None]
    if rep.kind == "projection" and ev_kap and rep.dap_total_gycm2:
        r = rep.dap_total_gycm2 / sum(ev_kap) if sum(ev_kap) else None
        if r is not None and not (0.5 <= r <= 2):
            issues.append({"level": "study", "field": "dap_total_gycm2", "value": rep.dap_total_gycm2,
                           "kind": "inconsistent",
                           "msg": f"Total KAP {_fmt(rep.dap_total_gycm2)} Gy·cm² is {r:.2g}× the sum of the "
                                  f"irradiation events ({_fmt(sum(ev_kap))} Gy·cm²)"})
    for u in getattr(rep, "unit_issues", []) or []:
        issues.append({"level": "study", "field": "unit", "value": None, "kind": "unit", "msg": u})
    return issues


def merge(old: list | None, new: list[dict], limit: int = 50) -> list[dict] | None:
    """Combine issues; the same message on many events is kept once with a count (n)."""
    out = [dict(i) for i in (old or [])]
    idx = {(i.get("field"), i.get("msg")): i for i in out}
    for i in new:
        k = (i.get("field"), i.get("msg"))
        if k in idx:
            if i.get("event_uid") and i.get("event_uid") != idx[k].get("event_uid"):
                idx[k]["n"] = idx[k].get("n", 1) + 1
            continue
        j = dict(i)
        out.append(j)
        idx[k] = j
    return out[:limit] or None
