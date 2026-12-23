"""Build-your-own dashboard charts (v0.12).

A custom chart is a small JSON spec the user assembles in the dashboard editor:

    {"level": "study" | "event",          # one row per study, or one per irradiation event (CT series / fluoro run)
     "chart": "line" | "bar" | "hist" | "scatter" | "box" | "table" | "number",
     "x": field, "y": field, "agg": "count" | "mean" | "median" | ..., "bucket": "day" | "week" | "month" | ...,
     "group": field (category, optional),   # one series per value (scanner, protocol, sex, ...)
     "filters": {"modality", "devices", "protocol", "days", "age_min", "age_max", "sex"},
     "where": [{"field", "op", "value"}],   # up to 5 extra conditions on any field
     "ref": {"value": number, "label": text}}  # optional reference line (e.g. a DRL)

Every field the app stores from the RDSR / DICOM header is offered (study totals, patient size, centring, noise,
CMS1074, organ doses, and per-event technique: kVp, mA, pitch, collimation, C-arm angles, SID, field size, ...).
Axis titles are generated from the field labels and units, so every chart has labelled x and y axes with units.
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import IrradiationEvent, Patient, ProtocolMapping, StandardProtocol, Study

MAX_ROWS = 200_000
MAX_SERIES = 10
MAX_CATS = 40


@dataclass(frozen=True)
class F:
    label: str
    unit: str
    kind: str  # num | cat | time
    level: str  # study | event (event fields can also read their study's fields)
    get: Callable
    group: str
    mod: str = ""  # CT | XA | "" (any)


def _study(r):
    return r if isinstance(r, Study) else r.study


def S(fn):  # study-level getter usable on events too
    return lambda r: fn(_study(r))


def _age(s):
    return s.patient_age_years


def _bmi(s):
    if s.patient_weight_kg and s.patient_height_m:
        return s.patient_weight_kg / s.patient_height_m ** 2
    return None


def _cent(key):
    return lambda s: (s.centering or {}).get(key)


def _age_band(s):
    a = s.patient_age_years
    if a is None:
        return None
    for hi, lab in ((1, "0–<1 y"), (5, "1–4 y"), (10, "5–9 y"), (15, "10–14 y"), (18, "15–17 y"), (40, "18–39 y"),
                    (65, "40–64 y"), (200, "65+ y")):
        if a < hi:
            return lab


def _size_band(s):
    d = s.effective_diameter_cm or s.wed_cm
    if d is None:
        return None
    for hi, lab in ((15, "<15 cm"), (20, "15–20 cm"), (25, "20–25 cm"), (30, "25–30 cm"), (35, "30–35 cm"),
                    (40, "35–40 cm"), (999, "≥40 cm")):
        if d < hi:
            return lab


def _shift(s):
    h = s.study_datetime.hour
    return "Day (07–15)" if 7 <= h < 15 else "Evening (15–23)" if 15 <= h < 23 else "Night (23–07)"


def _organ(key):
    return lambda s: ((s.organ_doses or {}).get("organs_mgy") or {}).get(key)


def _sp(s):
    sp = s.standard_protocol
    return sp.name if sp else "Not grouped"


FIELDS: dict[str, F] = {}


def _add(key, *a, **kw):
    FIELDS[key] = F(*a, **kw)


# --- when ------------------------------------------------------------------------------------------------------
_add("date", "Study date", "", "time", "study", S(lambda s: s.study_datetime), "When")
_add("hour", "Hour of day", "h", "cat", "study", S(lambda s: f"{s.study_datetime.hour:02d}"), "When")
_add("weekday", "Day of week", "", "cat", "study",
     S(lambda s: ["1 Mon", "2 Tue", "3 Wed", "4 Thu", "5 Fri", "6 Sat", "7 Sun"][s.study_datetime.weekday()]), "When")
_add("shift", "Shift", "", "cat", "study", S(_shift), "When")
# --- who / where -----------------------------------------------------------------------------------------------
_add("modality", "Modality", "", "cat", "study", S(lambda s: {"XA": "Fluoro/IR"}.get(s.modality, s.modality)), "Exam")
_add("scanner", "Scanner / room", "", "cat", "study", S(lambda s: s.device.label if s.device else None), "Exam")
_add("manufacturer", "Manufacturer", "", "cat", "study", S(lambda s: s.device.manufacturer if s.device else None), "Exam")
_add("model", "Scanner model", "", "cat", "study", S(lambda s: s.device.model if s.device else None), "Exam")
_add("institution", "Institution", "", "cat", "study", S(lambda s: s.device.institution if s.device else None), "Exam")
_add("std_protocol", "Standard protocol", "", "cat", "study", S(_sp), "Exam")
_add("description", "Study description (as sent)", "", "cat", "study", S(lambda s: s.study_description), "Exam")
_add("operator", "Operator / technologist", "", "cat", "study", S(lambda s: s.operator), "Exam")
_add("performing", "Performing physician", "", "cat", "study", S(lambda s: s.performing_physician), "Exam")
_add("referring", "Referring physician", "", "cat", "study", S(lambda s: s.referring_physician), "Exam")
_add("alerted", "Raised an alert", "", "cat", "study", S(lambda s: "Yes" if s.alerts else "No"), "Exam")
_add("cms_status", "CMS1074 result", "", "cat", "study", S(lambda s: s.cms_status), "Exam", "CT")
# --- patient ---------------------------------------------------------------------------------------------------
_add("age", "Patient age", "y", "num", "study", S(_age), "Patient")
_add("age_band", "Age group", "", "cat", "study", S(_age_band), "Patient")
_add("sex", "Patient sex", "", "cat", "study", S(lambda s: (s.patient.sex or "").upper()[:1] or None if s.patient else None), "Patient")
_add("weight", "Patient weight", "kg", "num", "study", S(lambda s: s.patient_weight_kg), "Patient")
_add("height", "Patient height", "cm", "num", "study", S(lambda s: s.patient_height_m * 100 if s.patient_height_m else None), "Patient")
_add("bmi", "Body mass index", "kg/m²", "num", "study", S(_bmi), "Patient")
_add("diameter", "Effective diameter", "cm", "num", "study", S(lambda s: s.effective_diameter_cm), "Patient", "CT")
_add("wed", "Water-equivalent diameter", "cm", "num", "study", S(lambda s: s.wed_cm), "Patient", "CT")
_add("size_band", "Patient size group", "", "cat", "study", S(_size_band), "Patient", "CT")
# --- CT study --------------------------------------------------------------------------------------------------
_add("ctdivol_max", "CTDIvol (highest series)", "mGy", "num", "study", S(lambda s: s.ctdivol_max_mgy), "CT exam", "CT")
_add("ctdivol_sum", "CTDIvol (sum of series)", "mGy", "num", "study", S(lambda s: s.ctdivol_sum_mgy), "CT exam", "CT")
_add("dlp_total", "DLP (total)", "mGy·cm", "num", "study", S(lambda s: s.dlp_total_mgycm), "CT exam", "CT")
_add("ssde_max", "SSDE (highest series)", "mGy", "num", "study", S(lambda s: s.ssde_max_mgy), "CT exam", "CT")
_add("e_dlp", "Effective dose (DLP × k)", "mSv", "num", "study", S(lambda s: s.effective_dose_msv), "CT exam", "CT")
_add("e_icrp", "Effective dose (organ doses, ICRP 103)", "mSv", "num", "study",
     S(lambda s: s.effective_dose_icrp103_msv), "CT exam", "CT")
_add("e_best", "Effective dose (organ method if available, else DLP × k)", "mSv", "num", "study",
     S(lambda s: s.effective_dose_icrp103_msv if s.effective_dose_icrp103_msv is not None else s.effective_dose_msv),
     "CT exam", "CT")
_add("noise", "Global noise", "HU", "num", "study", S(lambda s: s.global_noise_hu), "CT exam", "CT")
_add("cms_sadlp", "CMS1074 size-adjusted DLP", "mGy·cm", "num", "study", S(lambda s: s.cms_size_adjusted_dlp), "CT exam", "CT")
_add("offcentre", "Off-centre distance (radial)", "cm", "num", "study", S(_cent("radial_cm")), "CT exam", "CT")
_add("offcentre_v", "Off-centre, vertical (+ above iso)", "cm", "num", "study", S(_cent("vertical_cm")), "CT exam", "CT")
_add("offcentre_l", "Off-centre, lateral", "cm", "num", "study", S(_cent("lateral_cm")), "CT exam", "CT")
_add("n_events", "Number of irradiation events", "count", "num", "study", S(lambda s: s.event_count), "CT exam")
# --- fluoro study ----------------------------------------------------------------------------------------------
_add("kap_total", "KAP (total)", "Gy·cm²", "num", "study", S(lambda s: s.dap_total_gycm2), "Fluoro exam", "XA")
_add("kar_total", "Ka,r (total)", "Gy", "num", "study", S(lambda s: s.rp_dose_total_gy), "Fluoro exam", "XA")
_add("kar_plane", "Ka,r (highest plane)", "Gy", "num", "study", S(lambda s: s.rp_dose_max_plane_gy), "Fluoro exam", "XA")
_add("kap_fluoro", "KAP, fluoroscopy", "Gy·cm²", "num", "study", S(lambda s: s.fluoro_dap_gycm2), "Fluoro exam", "XA")
_add("kap_acq", "KAP, acquisition", "Gy·cm²", "num", "study", S(lambda s: s.acq_dap_gycm2), "Fluoro exam", "XA")
_add("kar_fluoro", "Ka,r, fluoroscopy", "Gy", "num", "study", S(lambda s: s.fluoro_rp_dose_gy), "Fluoro exam", "XA")
_add("kar_acq", "Ka,r, acquisition", "Gy", "num", "study", S(lambda s: s.acq_rp_dose_gy), "Fluoro exam", "XA")
_add("fluoro_min", "Fluoroscopy time", "min", "num", "study",
     S(lambda s: s.fluoro_time_s / 60 if s.fluoro_time_s is not None else None), "Fluoro exam", "XA")
_add("acq_s", "Acquisition time", "s", "num", "study", S(lambda s: s.acq_time_s), "Fluoro exam", "XA")
_add("frames", "Acquisition frames", "count", "num", "study", S(lambda s: s.frames_total), "Fluoro exam", "XA")
_add("psd", "Peak skin dose", "Gy", "num", "study", S(lambda s: s.psd_gy), "Fluoro exam", "XA")
_add("kap_per_min", "KAP per fluoro minute", "Gy·cm²/min", "num", "study",
     S(lambda s: s.dap_total_gycm2 / (s.fluoro_time_s / 60) if s.dap_total_gycm2 and s.fluoro_time_s else None),
     "Fluoro exam", "XA")
# --- organ doses (selected method) -----------------------------------------------------------------------------
for _k, _lab in (("brain", "Brain"), ("eye_lens", "Eye lens"), ("thyroid", "Thyroid"), ("lung", "Lungs"),
                 ("breast", "Breast"), ("heart", "Heart"), ("liver", "Liver"), ("stomach", "Stomach"),
                 ("kidneys", "Kidneys"), ("colon", "Colon"), ("bladder", "Urinary bladder"), ("red_marrow", "Red marrow"),
                 ("ovaries", "Ovaries"), ("testes", "Testes"), ("uterus", "Uterus"), ("prostate", "Prostate")):
    _add(f"organ_{_k}", f"Organ dose: {_lab}", "mGy", "num", "study", S(_organ(_k)), "Organ dose", "CT")
# --- per irradiation event -------------------------------------------------------------------------------------
E = lambda attr: (lambda r: getattr(r, attr) if isinstance(r, IrradiationEvent) else None)  # noqa: E731
for key, lab, unit, attr, mod in (
        ("ev_kvp", "Tube voltage", "kV", "kvp", ""), ("ev_ma", "Tube current", "mA", "tube_current_ma", ""),
        ("ev_exp_s", "Exposure time", "s", "exposure_time_s", ""),
        ("ev_ctdivol", "CTDIvol (series)", "mGy", "ctdivol_mgy", "CT"), ("ev_dlp", "DLP (series)", "mGy·cm", "dlp_mgycm", "CT"),
        ("ev_ssde", "SSDE (series)", "mGy", "ssde_mgy", "CT"), ("ev_pitch", "Pitch factor", "ratio", "pitch", "CT"),
        ("ev_coll", "Total collimation", "mm", "total_collimation_mm", "CT"),
        ("ev_wed", "Diameter used for SSDE", "cm", "wed_cm", "CT"),
        ("ev_kap", "KAP (event)", "Gy·cm²", "dap_gycm2", "XA"), ("ev_kar", "Ka,r (event)", "Gy", "rp_dose_gy", "XA"),
        ("ev_primary", "C-arm primary angle (+ LAO)", "°", "primary_angle_deg", "XA"),
        ("ev_secondary", "C-arm secondary angle (+ cranial)", "°", "secondary_angle_deg", "XA"),
        ("ev_pulse", "Pulse rate", "pulses/s", "pulse_rate", "XA"), ("ev_npulses", "Number of pulses", "count", "number_of_pulses", "XA"),
        ("ev_dur", "Irradiation duration", "s", "irradiation_duration_s", "XA"),
        ("ev_sid", "Source–detector distance", "mm", "source_detector_mm", "XA"),
        ("ev_sod", "Source–isocentre distance", "mm", "source_isocenter_mm", "XA"),
        ("ev_table_h", "Table height", "mm", "table_height_mm", "XA"),
        ("ev_field", "Field area at detector", "cm²", "field_area_cm2", "XA")):
    _add(key, lab, unit, "num", "event", E(attr), "Per event (series / run)", mod)
_add("ev_scanlen", "Scan length", "cm", "num", "event",
     lambda r: r.scanning_length_mm / 10 if isinstance(r, IrradiationEvent) and r.scanning_length_mm else None,
     "Per event (series / run)", "CT")
for key, lab, attr, mod in (("ev_type", "Event type", "event_type", ""), ("ev_protocol", "Series / run protocol", "protocol", ""),
                            ("ev_region", "Target region", "target_region", ""), ("ev_plane", "Acquisition plane", "acquisition_plane", "XA"),
                            ("ev_ct_type", "CT acquisition type", "ct_acquisition_type", "CT"),
                            ("ev_phantom", "CTDI phantom", "phantom", "CT")):
    _add(key, lab, "", "cat", "event", E(attr), "Per event (series / run)", mod)
_add("ev_kvp_cat", "Tube voltage (as category)", "kV", "cat", "event",
     lambda r: f"{r.kvp:g} kV" if isinstance(r, IrradiationEvent) and r.kvp else None, "Per event (series / run)")

AGGS = {"count": "Number of", "mean": "Mean", "median": "Median", "p25": "25th percentile", "p75": "75th percentile",
        "p90": "90th percentile", "p95": "95th percentile", "min": "Minimum", "max": "Maximum", "sum": "Total"}
CHARTS = {"line": "Line over time", "bar": "Bars by category", "hist": "Histogram (distribution)",
          "scatter": "Scatter (one dot per row)", "box": "Box plot by category", "table": "Table",
          "number": "Single number"}
BUCKETS = {"day": "Day", "week": "Week", "month": "Month", "quarter": "Quarter"}
OPS = {">": ">", ">=": "≥", "<": "<", "<=": "≤", "=": "=", "!=": "≠", "contains": "contains"}

IDEAS = {
    "kvp_by_scanner": ("kV used per CT scanner", dict(level="event", chart="bar", x="scanner", y="ev_kvp", agg="mean",
                                                      group="ev_kvp_cat", filters={"modality": "CT"})),
    "ctdi_vs_wed": ("CTDIvol vs patient size, by scanner", dict(level="study", chart="scatter", x="diameter", y="ctdivol_max",
                                                               group="scanner", filters={"modality": "CT"})),
    "dlp_by_hour": ("Median DLP by hour of day", dict(level="study", chart="bar", x="hour", y="dlp_total", agg="median",
                                                      filters={"modality": "CT"})),
    "pitch_by_protocol": ("Pitch by series protocol", dict(level="event", chart="box", x="ev_protocol", y="ev_pitch",
                                                          filters={"modality": "CT"})),
    "fluoro_by_operator": ("Fluoro time by performing physician", dict(level="study", chart="box", x="performing",
                                                                      y="fluoro_min", filters={"modality": "XA"})),
    "kar_by_angle": ("Ka,r per run vs C-arm angle", dict(level="event", chart="scatter", x="ev_primary", y="ev_kar",
                                                         group="scanner", filters={"modality": "XA"})),
    "kap_monthly": ("Monthly 75th percentile KAP per room", dict(level="study", chart="line", x="date", bucket="month",
                                                                y="kap_total", agg="p75", group="scanner",
                                                                filters={"modality": "XA", "days": 365})),
    "offcentre_by_tech": ("Off-centre distance by technologist", dict(level="study", chart="box", x="operator",
                                                                     y="offcentre", filters={"modality": "CT"})),
    "noise_vs_ssde": ("Image noise vs SSDE", dict(level="study", chart="scatter", x="ssde_max", y="noise",
                                                  group="std_protocol", filters={"modality": "CT"})),
    "peds_ctdi_by_age": ("Paediatric CTDIvol by age group", dict(level="study", chart="box", x="age_band",
                                                                 y="ctdivol_max", filters={"modality": "CT", "age_max": 18})),
}


# ------------------------------------------------------------------------------------------------- validation


# --- v0.15: every other report item a scanner sends (vendor codes, private header values) --------------------
EXTRA_GROUP = "Other report items"
_EXTRA = {"t": 0.0}


def _ev_extra(key):
    return lambda r: (r.extras or {}).get(key) if isinstance(r, IrradiationEvent) else None


def _st_extra(key):
    return S(lambda s: (s.extras or {}).get(key))


def ensure_extras(db: Session | None = None, ttl: float = 60.0) -> None:
    """Register custom-chart fields for the report items in the code catalogue (refreshed at most once a minute)."""
    import time

    if time.monotonic() - _EXTRA["t"] < ttl:
        return
    from .models import ReportCode

    def load(sess):
        return sess.execute(select(ReportCode.key, ReportCode.level, ReportCode.meaning, ReportCode.unit,
                                   ReportCode.vt, ReportCode.modality)).all()

    try:
        if db is None:
            from .db import session_scope

            with session_scope() as sess:
                rows = load(sess)
        else:
            rows = load(db)
    except Exception:  # table missing on a very old database, or no database in a unit test
        return
    for k in [k for k, f in FIELDS.items() if f.group == EXTRA_GROUP]:
        del FIELDS[k]
    mods: dict = defaultdict(set)
    for key, level, meaning, unit, vt, mod in rows:
        mods[(key, level)].add(mod)
    for key, level, meaning, unit, vt, mod in rows:
        fk = f"x:{level}:{key}"
        if fk in FIELDS:
            continue
        scheme, _, code = key.partition(":")
        tag = key if key.startswith("PRIV:") else f"{scheme} {code}"
        label = f"{(meaning or code)[:60]} [{tag}]" if not key.startswith("PRIV:") else (meaning or key)[:80]
        ms = mods[(key, level)]
        FIELDS[fk] = F(label, unit or "", "num" if vt == "NUM" else "cat", level,
                       _ev_extra(key) if level == "event" else _st_extra(key), EXTRA_GROUP,
                       next(iter(ms)) if len(ms) == 1 else "")
    _EXTRA["t"] = time.monotonic()


def reset_extras() -> None:
    _EXTRA["t"] = 0.0


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def clean_spec(sp, db: Session | None = None) -> dict:
    ensure_extras(db)
    sp = sp if isinstance(sp, dict) else {}
    out = {"level": "event" if sp.get("level") == "event" else "study",
           "chart": sp.get("chart") if sp.get("chart") in CHARTS else "bar"}
    ok = lambda k: k in FIELDS and (out["level"] == "event" or FIELDS[k].level == "study")  # noqa: E731
    for k in ("x", "y", "group"):
        if ok(sp.get(k)):
            out[k] = sp[k]
    out["agg"] = sp.get("agg") if sp.get("agg") in AGGS else ("count" if "y" not in out else "median")
    out["bucket"] = sp.get("bucket") if sp.get("bucket") in BUCKETS else "week"
    f = sp.get("filters") if isinstance(sp.get("filters"), dict) else {}
    cf = {}
    if f.get("modality") in ("CT", "XA", "DX"):
        cf["modality"] = f["modality"]
    ids = sorted({int(x) for x in (f.get("devices") or []) if str(x).isdigit()})[:50]
    if ids:
        cf["devices"] = ids
    if str(f.get("protocol") or "").isdigit():
        cf["protocol"] = int(f["protocol"])
    if _num(f.get("days")):
        cf["days"] = int(max(1, min(3650, _num(f["days"]))))
    for k in ("age_min", "age_max"):
        if _num(f.get(k)) is not None:
            cf[k] = _num(f[k])
    if f.get("sex") in ("M", "F"):
        cf["sex"] = f["sex"]
    out["filters"] = cf
    where = []
    for c in (sp.get("where") or [])[:5]:
        if isinstance(c, dict) and ok(c.get("field")) and c.get("op") in OPS and str(c.get("value", "")).strip():
            where.append({"field": c["field"], "op": c["op"], "value": str(c["value"])[:80]})
    out["where"] = where
    ref = sp.get("ref") if isinstance(sp.get("ref"), dict) else {}
    if _num(ref.get("value")) is not None:
        out["ref"] = {"value": _num(ref["value"]), "label": str(ref.get("label") or "Reference")[:30]}
    return out


def problems(sp: dict) -> list[str]:
    """What the user still has to choose before the chart can be drawn (shown in the builder)."""
    c, x, y = sp["chart"], sp.get("x"), sp.get("y")
    kx = FIELDS[x].kind if x else None
    ky = FIELDS[y].kind if y else None
    need = []
    if c == "line" and kx != "time":
        need.append("A line chart needs “Study date” on the x axis.")
    if c in ("bar", "box", "table") and kx != "cat":
        need.append("Choose a category for the x axis (scanner, protocol, hour, operator, ...).")
    if c in ("hist",) and kx != "num":
        need.append("A histogram needs a number field on the x axis.")
    if c == "scatter" and (kx != "num" or ky != "num"):
        need.append("A scatter plot needs number fields on both axes.")
    if c in ("box",) and ky != "num":
        need.append("A box plot needs a number field on the y axis.")
    if c in ("line", "bar", "table", "number") and sp["agg"] != "count" and ky != "num":
        need.append("Choose a number field for the y axis, or use “Number of” (count).")
    return need


# ------------------------------------------------------------------------------------------------- data


def _rows(db: Session, sp: dict, ctx_days: int, ctx_devices: list[int]):
    f = sp["filters"]
    days = f.get("days") or ctx_days
    since = datetime.now() - timedelta(days=days)
    devs = f.get("devices") or ctx_devices
    if sp["level"] == "event":
        q = (select(IrradiationEvent).join(Study, Study.id == IrradiationEvent.study_id)
             .options(joinedload(IrradiationEvent.study).joinedload(Study.device),
                      joinedload(IrradiationEvent.study).joinedload(Study.patient)))
    else:
        q = select(Study).options(joinedload(Study.device), joinedload(Study.patient), joinedload(Study.alerts))
    q = q.where(Study.study_datetime >= since)
    if f.get("modality"):
        q = q.where(Study.modality == f["modality"])
    if devs:
        q = q.where(Study.device_id.in_(devs))
    if f.get("protocol"):
        q = q.where(Study.protocol_mapping_id.in_(select(ProtocolMapping.id).where(
            ProtocolMapping.standard_protocol_id == f["protocol"], ProtocolMapping.status.in_(("approved", "auto")))))
    if f.get("age_min") is not None:
        q = q.where(Study.patient_age_years >= f["age_min"])
    if f.get("age_max") is not None:
        q = q.where(Study.patient_age_years < f["age_max"])
    if f.get("sex"):
        q = q.join(Patient, Patient.id == Study.patient_id).where(Patient.sex == f["sex"])
    rows = db.scalars(q.limit(MAX_ROWS)).unique().all()
    for c in sp["where"]:
        rows = [r for r in rows if _match(FIELDS[c["field"]].get(r), c["op"], c["value"])]
    return rows, days


def _match(v, op, target) -> bool:
    if v is None:
        return False
    if op == "contains":
        return str(target).lower() in str(v).lower()
    t = _num(target)
    if isinstance(v, (int, float)) and t is not None:
        return {">": v > t, ">=": v >= t, "<": v < t, "<=": v <= t, "=": v == t, "!=": v != t}[op]
    s, t = str(v).lower(), str(target).lower()
    return {"=": s == t, "!=": s != t}.get(op, False)


def _pct(vals, q):
    vals = sorted(vals)
    if not vals:
        return None
    k = (len(vals) - 1) * q
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)


def aggregate(vals: list, agg: str):
    if agg == "count":
        return len(vals)
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    return {"mean": lambda: statistics.fmean(vals), "median": lambda: _pct(vals, .5), "p25": lambda: _pct(vals, .25),
            "p75": lambda: _pct(vals, .75), "p90": lambda: _pct(vals, .9), "p95": lambda: _pct(vals, .95),
            "min": lambda: min(vals), "max": lambda: max(vals), "sum": lambda: sum(vals)}[agg]()


def _bucket(dt: datetime, b: str) -> str:
    if b == "day":
        return dt.strftime("%Y-%m-%d")
    if b == "week":
        return (dt - timedelta(days=dt.weekday())).strftime("%Y-%m-%d")
    if b == "month":
        return dt.strftime("%Y-%m")
    return f"{dt.year}-Q{(dt.month - 1) // 3 + 1}"


def _lc(label: str) -> str:
    """Lower-case the first letter for use mid-sentence, but keep acronyms and symbols (DLP, CTDIvol, Ka,r, KAP)."""
    first = label.split(" ")[0]
    if any(ch.isupper() for ch in first[1:]) or "," in first or first in ("Ka", "SID", "SOD"):
        return label
    return label[0].lower() + label[1:]


def axis_title(key: str | None, agg: str | None = None, level: str = "study") -> str:
    noun = "Irradiation events" if level == "event" else "Studies"
    if key is None or agg == "count":
        return f"{noun} (count)"
    f = FIELDS[key]
    unit = f" ({f.unit})" if f.unit else ""
    return (f"{AGGS[agg]} {_lc(f.label)}" if agg else f.label) + unit


def _r(v, n=4):
    return None if v is None else float(f"{v:.{n}g}")


def auto_title(sp: dict) -> str:
    x, y, g, c = sp.get("x"), sp.get("y"), sp.get("group"), sp["chart"]
    lab = lambda k: FIELDS[k].label  # noqa: E731
    low = lambda k: _lc(FIELDS[k].label)  # noqa: E731
    if c == "scatter" and x and y:
        t = f"{lab(y)} vs {low(x)}"
    elif c == "hist" and x:
        t = f"Distribution of {low(x)}"
    elif c == "box" and x and y:
        t = f"{lab(y)} by {low(x)}"
    elif x or y:
        what = "Number of " + ("events" if sp["level"] == "event" else "studies") if sp["agg"] == "count" or not y \
            else f"{AGGS[sp['agg']]} {low(y)}"
        t = what + (f" by {low(x)}" if x else "")
    else:
        t = "Custom chart"
    return t + (f", per {low(g)}" if g and c != "number" else "")


def compute(db: Session, sp: dict, ctx_days: int = 30, ctx_devices: list[int] | None = None) -> dict:
    sp = clean_spec(sp, db)
    need = problems(sp)
    if need:
        return {"chart": sp["chart"], "need": need, "title": auto_title(sp)}
    rows, days = _rows(db, sp, ctx_days, ctx_devices or [])
    c, agg = sp["chart"], sp["agg"]
    fx = FIELDS[sp["x"]] if sp.get("x") else None
    fy = FIELDS[sp["y"]] if sp.get("y") else None
    fg = FIELDS[sp["group"]] if sp.get("group") else None
    gy = fy.get if fy else (lambda r: 1)
    out = {"chart": c, "n": len(rows), "days": days, "ref": sp.get("ref"), "level": sp["level"], "title": auto_title(sp),
           "spec": sp}
    grp = (lambda r: fg.get(r) or "(blank)") if fg else (lambda r: "All")

    if c == "number":
        out.update(value=_r(aggregate([gy(r) for r in rows], agg)), label=axis_title(sp.get("y"), agg, sp["level"]))
        return out
    if c == "scatter":
        pts = defaultdict(list)
        for r in rows:
            xv, yv = fx.get(r), fy.get(r)
            if xv is not None and yv is not None:
                pts[grp(r)].append([_r(xv), _r(yv), _study(r).id])
        series = sorted(pts.items(), key=lambda kv: -len(kv[1]))[:MAX_SERIES]
        out.update(series=[{"label": k, "points": v[:4000]} for k, v in series],
                   xTitle=axis_title(sp["x"]), yTitle=axis_title(sp["y"]))
        return out
    if c == "hist":
        vals_by = defaultdict(list)
        for r in rows:
            v = fx.get(r)
            if v is not None:
                vals_by[grp(r)].append(v)
        allv = sorted(v for vs in vals_by.values() for v in vs)
        if len(allv) < 2:
            out.update(empty=True)
            return out
        lo, hi = allv[0], _pct(allv, .99)
        nb = 20
        step = (hi - lo) / nb or 1
        labels = [_r(lo + step * (i + .5), 3) for i in range(nb)]
        series = []
        for k, vs in sorted(vals_by.items(), key=lambda kv: -len(kv[1]))[:MAX_SERIES]:
            counts = [0] * nb
            for v in vs:
                if v <= hi:
                    counts[min(nb - 1, int((v - lo) / step))] += 1
            series.append({"label": k, "data": counts})
        out.update(labels=labels, series=series, xTitle=axis_title(sp["x"]), yTitle=axis_title(None, "count", sp["level"]),
                   median=_r(_pct(allv, .5)), p75=_r(_pct(allv, .75)), lo=lo, step=step)
        return out

    # line / bar / box / table: x is time or category
    if fx.kind == "time":
        xk = lambda r: _bucket(fx.get(r), sp["bucket"])  # noqa: E731
    else:
        xk = lambda r: fx.get(r)  # noqa: E731
    cells: dict[tuple, list] = defaultdict(list)
    xn: dict = defaultdict(int)
    for r in rows:
        xv = xk(r)
        if xv is None:
            continue
        xn[xv] += 1
        cells[(str(xv), grp(r))].append(gy(r))
    if fx.kind == "time":
        labels = sorted({str(k) for k in xn})
    else:  # categories: most frequent first (alphabetical for hours/weekdays/bands)
        ordered = fx is FIELDS.get("hour") or fx is FIELDS.get("weekday") or sp["x"] in ("age_band", "size_band", "shift")
        labels = sorted((str(k) for k in xn), key=(lambda k: k) if ordered else (lambda k: -xn[k]))[:MAX_CATS]
        if sp["x"] in ("age_band", "size_band"):
            order = ["0–<1 y", "1–4 y", "5–9 y", "10–14 y", "15–17 y", "18–39 y", "40–64 y", "65+ y",
                     "<15 cm", "15–20 cm", "20–25 cm", "25–30 cm", "30–35 cm", "35–40 cm", "≥40 cm"]
            labels.sort(key=lambda k: order.index(k) if k in order else 99)
    groups_n = defaultdict(int)
    for (xv, g), vs in cells.items():
        groups_n[g] += len(vs)
    groups = [g for g, _ in sorted(groups_n.items(), key=lambda kv: -kv[1])][:MAX_SERIES]
    out.update(labels=labels, xTitle=axis_title(sp["x"]) + (f" ({BUCKETS[sp['bucket']].lower()})" if fx.kind == "time" else ""))
    if c == "box":
        boxes = []
        for g in groups:
            stats = []
            for lab in labels:
                vs = sorted(v for v in cells.get((lab, g), []) if v is not None)
                stats.append(None if not vs else [_r(_pct(vs, q)) for q in (.05, .25, .5, .75, .95)] + [len(vs)])
            boxes.append({"label": g, "stats": stats})
        out.update(series=boxes, yTitle=axis_title(sp["y"]),
                   note="Box: 25th–75th percentile · line: median · whiskers: 5th–95th percentile")
        return out
    series = [{"label": g, "data": [_r(aggregate(cells.get((lab, g), []), agg)) if (lab, g) in cells else None
                                    for lab in labels],
               "n": [len(cells.get((lab, g), [])) for lab in labels]} for g in groups]
    out.update(series=series, yTitle=axis_title(sp.get("y"), agg, sp["level"]))
    if c == "table":
        out["aggs"] = {}
        for a in ("count", "median", "p75", "mean", "max"):
            if a != "count" and not fy:
                continue
            out["aggs"][AGGS[a]] = [_r(aggregate([v for g in groups for v in cells.get((lab, g), [])], a)) for lab in labels]
        out["unit"] = fy.unit if fy else ""
    return out


def field_options(db: Session | None = None) -> dict:
    ensure_extras(db)
    groups: dict[str, list] = defaultdict(list)
    for k, f in FIELDS.items():
        groups[f.group].append({"key": k, "label": f.label + (f" ({f.unit})" if f.unit else ""), "kind": f.kind,
                                "level": f.level, "mod": f.mod})
    return {"fields": groups, "aggs": AGGS, "charts": CHARTS, "buckets": BUCKETS, "ops": OPS,
            "ideas": {k: {"label": v[0], "spec": v[1]} for k, v in IDEAS.items()}}


METRIC_FIELD = {"ctdivol": "ctdivol_max", "dlp": "dlp_total", "ssde": "ssde_max", "e": "e_best", "noise": "noise",
                "diameter": "diameter", "kap": "kap_total", "kar": "kar_total", "psd": "psd", "fluoro_min": "fluoro_min",
                "frames": "frames"}
DRILL_LIMIT = 1000


def drill(db: Session, sp: dict, ctx_days: int = 30, ctx_devices: list[int] | None = None, x: str | None = None,
          g: str | None = None, lo: float | None = None, hi: float | None = None, field: str | None = None,
          date_from: datetime | None = None, date_to: datetime | None = None,
          hi_incl: bool = False) -> tuple[list[Study], int]:
    """The studies behind one point, bar, bin or box of a chart (click-through from any dashboard chart).

    Uses the same rows, buckets and groups as compute(), so the list matches the number that was hovered.
    Returns (studies newest first, up to DRILL_LIMIT; total number of matching studies)."""
    sp = clean_spec(sp, db)
    if date_from is not None:
        sp["filters"]["days"] = max(sp["filters"].get("days") or ctx_days, (datetime.now() - date_from).days + 2)
    rows, _days = _rows(db, sp, ctx_days, ctx_devices or [])
    if date_from is not None:
        rows = [r for r in rows if _study(r).study_datetime >= date_from]
    if date_to is not None:
        rows = [r for r in rows if _study(r).study_datetime < date_to]
    fx = FIELDS.get(sp.get("x") or "")
    if x is not None and fx is not None:
        key = (lambda r: _bucket(fx.get(r), sp["bucket"])) if fx.kind == "time" else fx.get
        rows = [r for r in rows if key(r) is not None and str(key(r)) == x]
    if g is not None and sp.get("group"):
        fg = FIELDS[sp["group"]]
        rows = [r for r in rows if str(fg.get(r) or "(blank)") == g]
    rf = FIELDS.get(field or "") or (fx if (lo is not None or hi is not None) else None)
    if rf is not None and (lo is not None or hi is not None):
        def inside(r):
            v = rf.get(r)
            return v is not None and (lo is None or v >= lo - 1e-9) and (hi is None or v < hi - 1e-9 or (hi_incl and v <= hi + 1e-9))
        rows = [r for r in rows if inside(r)]
    seen, studies = set(), []
    for r in rows:
        s = _study(r)
        if s.id not in seen:
            seen.add(s.id)
            studies.append(s)
    studies.sort(key=lambda s: s.study_datetime, reverse=True)
    return studies[:DRILL_LIMIT], len(studies)
