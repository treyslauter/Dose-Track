"""Scanner data check (v0.15): which expected values each scanner actually sends.

For each unit, the most recent studies are checked field by field. A field that never arrives from a scanner that
should send it (for example no CTDIvol, or no Ka,r from a fluoroscopy room) is shown as missing, with what it is
needed for. Report items DoseTrack does not read are listed next to it, so a physicist can map one to the missing
field with a code alias, without a software update.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from .models import Device, ReceivedObject, ReportCode, Study

N_STUDIES = 40
NEW_DAYS = 30

# (key, label, needed for, required?, getter on (study, events))
def _ev(f, only=None):
    def g(st, evs):
        sel = [e for e in evs if only is None or only(e)]
        if not sel:
            return None
        return sum(1 for e in sel if getattr(e, f) is not None) / len(sel)
    return g


def _st(f):
    return lambda st, evs: 1.0 if getattr(st, f) is not None else 0.0


def _helical(e):
    t = (e.ct_acquisition_type or "").lower()
    return "spiral" in t or "helical" in t


def _real_ct(e):
    return (e.ct_acquisition_type or "").lower() not in ("constant angle acquisition", "localizer")


def _fluoro(e):
    return (e.event_type or "").lower().startswith("fluoro")


FIELDS = {
    "CT": [
        ("ctdivol_mgy", "CTDIvol", "alerts, reference levels, SSDE", True, _ev("ctdivol_mgy", _real_ct)),
        ("dlp_mgycm", "DLP per series", "effective dose, organ dose, CMS1074", True, _ev("dlp_mgycm", _real_ct)),
        ("phantom", "CTDI phantom (16 / 32 cm)", "SSDE, effective dose", True, _ev("phantom", _real_ct)),
        ("protocol", "Protocol name", "protocol mapping, reference levels", True, _ev("protocol")),
        ("dlp_total_mgycm", "DLP total", "study totals", False, _st("dlp_total_mgycm")),
        ("kvp", "kVp", "technique charts, organ dose", False, _ev("kvp", _real_ct)),
        ("tube_current_ma", "Tube current", "technique charts", False, _ev("tube_current_ma", _real_ct)),
        ("pitch", "Pitch", "technique charts, simulator", False, _ev("pitch", _helical)),
        ("scanning_length_mm", "Scan length", "plausibility check, scan range", False, _ev("scanning_length_mm", _real_ct)),
        ("total_collimation_mm", "Total collimation", "bolus-tracking detection", False, _ev("total_collimation_mm", _real_ct)),
        ("z_top_mm", "Scan range z positions", "scan range on the phantom, organ dose", False, _ev("z_top_mm", _real_ct)),
        ("wed_cm", "Patient size from the scanner (WED)", "SSDE without PACS images", False, _ev("wed_cm", _real_ct)),
        ("operator", "Operator name", "technologist scorecards", False, _st("operator")),
        ("patient_weight_kg", "Patient weight", "reason ranking, size checks", False, _st("patient_weight_kg")),
    ],
    "XA": [
        ("dap_total_gycm2", "KAP total", "alerts, reference levels", True, _st("dap_total_gycm2")),
        ("rp_dose_total_gy", "Ka,r total", "alerts (NCRP 168), skin follow-up", True, _st("rp_dose_total_gy")),
        ("fluoro_time_s", "Fluoroscopy time", "alerts, reference levels", True, _st("fluoro_time_s")),
        ("rp_dose_gy", "Ka,r per run", "skin dose map", True, _ev("rp_dose_gy")),
        ("primary_angle_deg", "C-arm angles", "skin dose map (C-arm rooms)", False, _ev("primary_angle_deg")),
        ("dap_gycm2", "KAP per run", "skin dose map, run charts", False, _ev("dap_gycm2")),
        ("kvp", "kVp", "skin dose map (backscatter), charts", False, _ev("kvp")),
        ("field_area_cm2", "Field size", "skin dose map", False, _ev("field_area_cm2")),
        ("source_detector_mm", "Source-detector distance", "skin dose map", False, _ev("source_detector_mm")),
        ("table_height_mm", "Table position", "skin dose map", False, _ev("table_height_mm")),
        ("pulse_rate", "Pulse rate", "technique charts", False, _ev("pulse_rate", _fluoro)),
        ("reference_point_definition", "Reference point definition", "skin dose map", False,
         _st("reference_point_definition")),
        ("operator", "Operator name", "scorecards", False, _st("operator")),
    ],
}
FIELDS["DX"] = [f for f in FIELDS["XA"] if f[0] in ("dap_total_gycm2", "dap_gycm2", "kvp", "operator")]


def device_report(db: Session, dev: Device, n: int = N_STUDIES) -> dict:
    mod = dev.category if dev.category in FIELDS else "CT"
    studies = db.scalars(select(Study).where(Study.device_id == dev.id).options(selectinload(Study.events))
                         .order_by(Study.study_datetime.desc()).limit(n)).all()
    first = db.scalar(select(func.min(Study.study_datetime)).where(Study.device_id == dev.id))
    total = db.scalar(select(func.count()).select_from(Study).where(Study.device_id == dev.id)) or 0
    rows = []
    for key, label, need, req, getter in FIELDS[mod]:
        vals = [getter(st, st.events) for st in studies]
        vals = [v for v in vals if v is not None]
        pct = round(100 * sum(vals) / len(vals)) if vals else None
        status = "na" if pct is None else ("ok" if pct >= 90 else ("missing" if pct == 0 else "partial"))
        rows.append({"key": key, "label": label, "needed": need, "required": req, "pct": pct, "status": status})
    issues = Counter()
    unit_msgs: Counter = Counter()
    for st in studies:
        for i in st.data_issues or []:
            issues[i.get("kind")] += 1
            if i.get("kind") == "unit":
                unit_msgs[i.get("msg")] += 1
    extras = []
    for rc in db.scalars(select(ReportCode).where(ReportCode.modality == mod)).all():
        if dev.id not in (rc.device_ids or []):
            continue
        k = rc.key
        if rc.level == "event":
            have = [any(k in (e.extras or {}) for e in st.events) for st in studies]
        else:
            have = [k in (st.extras or {}) for st in studies]
        extras.append({"key": k, "level": rc.level, "meaning": rc.meaning, "unit": rc.unit, "vt": rc.vt,
                       "example": rc.example, "pct": round(100 * sum(have) / len(have)) if have else 0,
                       "private": k.startswith("PRIV:"), "vendor": not k.startswith(("DCM:", "PRIV:"))})
    extras.sort(key=lambda x: (x["private"], not x["vendor"], -x["pct"], x["key"]))
    errors = db.scalar(select(func.count()).select_from(ReceivedObject).where(
        ReceivedObject.status == "error", ReceivedObject.received_at >= datetime.now() - timedelta(days=30)))
    src = Counter(st.dose_source or "rdsr" for st in studies)
    unconfirmed = sum(1 for st in studies if st.dose_source == "ocr" and not st.dose_confirmed_at)
    missing_req = [r for r in rows if r["required"] and r["status"] == "missing"]
    partial_req = [r for r in rows if r["required"] and r["status"] == "partial"]
    return {
        "device": dev, "modality": mod, "n": len(studies), "total": total, "first_seen": first,
        "new": bool(first and first >= datetime.now() - timedelta(days=NEW_DAYS)),
        "fields": rows, "extras": extras, "issues": dict(issues), "unit_msgs": unit_msgs.most_common(5),
        "sources": dict(src), "main_source": src.most_common(1)[0][0] if src else None, "unconfirmed": unconfirmed,
        "missing_required": missing_req, "partial_required": partial_req, "recent_errors_all": errors or 0,
        "status": "fail" if missing_req else ("warn" if partial_req or issues else "ok"),
    }


def all_reports(db: Session, device_ids: list[int] | None = None) -> list[dict]:
    q = select(Device).where(Device.active.is_(True)).order_by(Device.category, Device.id)
    if device_ids:
        q = q.where(Device.id.in_(device_ids))
    out = []
    for d in db.scalars(q):
        r = device_report(db, d)
        if r["n"]:
            out.append(r)
    out.sort(key=lambda r: ({"fail": 0, "warn": 1, "ok": 2}[r["status"]], not r["new"], r["device"].label))
    return out


def health_problem(db: Session) -> tuple[str, str] | None:
    """For the health check: scanners whose reports lack a value DoseTrack needs."""
    bad = []
    for r in all_reports(db):
        if r["missing_required"]:
            bad.append(f"{r['device'].label}: no {', '.join(f['label'] for f in r['missing_required'])}")
    if bad:
        return "warn", "; ".join(bad[:4]) + (" …" if len(bad) > 4 else "")
    return None


SOURCE_LABELS = {"rdsr": "Dose report", "images": "CT image headers (DLP estimated)", "ocr": "Dose screen (OCR)"}


def screen_only_units(db: Session) -> list[dict]:
    """v0.16: dose screen layouts received, i.e. units that send a picture of the dose summary instead of a report."""
    from .models import DoseScreen, ScreenTemplate
    from .screenocr import layout_label

    out = []
    rows = db.execute(select(DoseScreen.layout_key, DoseScreen.modality, DoseScreen.status, func.count(),
                             func.max(DoseScreen.received_at))
                      .group_by(DoseScreen.layout_key, DoseScreen.modality, DoseScreen.status)).all()
    by: dict = {}
    for key, mod, status, n, last in rows:
        d = by.setdefault(key, {"layout_key": key, "label": layout_label(key), "modality": mod, "counts": Counter(),
                                "last": last})
        d["counts"][status] += n
        d["last"] = max(d["last"], last) if d["last"] and last else (d["last"] or last)
    tpls = {t.layout_key: t for t in db.scalars(select(ScreenTemplate))}
    for key, d in by.items():
        d["template"] = tpls.get(key)
        d["waiting"] = d["counts"].get("needs_template", 0) + d["counts"].get("needs_review", 0)
        first = db.scalar(select(DoseScreen.id).where(DoseScreen.layout_key == key,
                                                      DoseScreen.status.in_(("needs_template", "needs_review")),
                                                      DoseScreen.image_path.is_not(None))
                          .order_by(DoseScreen.received_at))
        d["open_id"] = first
        out.append(d)
    out.sort(key=lambda d: (d["template"] is not None, -d["waiting"], d["label"]))
    return out
