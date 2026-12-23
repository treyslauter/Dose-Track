"""Code aliases (v0.15): a physicist maps a vendor's non-standard report item to the standard field it stands for.

Stored in the app setting "code_aliases" as a list of {scheme, code, target, meaning, note, by, at}. The parser
renames the item to the standard DICOM code before reading values, so the value lands in the normal column
(CTDIvol, KAP, ...) and every calculation, alert and chart uses it. No code change or release is needed.
"""

from __future__ import annotations

import json
import time
from datetime import datetime

from sqlalchemy.orm import Session

from .models import AppSetting
from .rdsr import codes as C

KEY = "code_aliases"

# Standard fields a vendor item can be mapped to: (code, label, unit, modality)
TARGETS = [
    (C.CT_MEAN_CTDIVOL, "CTDIvol", "mGy", "CT"),
    (C.CT_DLP, "DLP (series)", "mGy·cm", "CT"),
    (C.CT_DLP_TOTAL, "DLP total", "mGy·cm", "CT"),
    (C.CT_SSDE, "SSDE", "mGy", "CT"),
    (C.CT_WED, "Water-equivalent diameter", "cm", "CT"),
    (C.CT_EFFECTIVE_DIAMETER, "Effective diameter", "cm", "CT"),
    (C.CT_PHANTOM_TYPE, "CTDI phantom type", "", "CT"),
    (C.CT_PITCH, "Pitch factor", "", "CT"),
    (C.CT_SCANNING_LENGTH, "Scanning length", "mm", "CT"),
    (C.CT_TOTAL_COLLIMATION, "Total collimation", "mm", "CT"),
    (C.CT_TOP_Z_SCAN, "Top z of scanning length", "mm", "CT"),
    (C.CT_BOTTOM_Z_SCAN, "Bottom z of scanning length", "mm", "CT"),
    (C.CT_MAX_TUBE_CURRENT, "Maximum tube current", "mA", "CT"),
    (C.CT_ACQUISITION_TYPE, "CT acquisition type", "", "CT"),
    (C.EVENT_DAP, "KAP (event)", "Gy·m²", "XA"),
    (C.EVENT_RP_DOSE, "Ka,r (event)", "Gy", "XA"),
    (C.DAP_TOTAL, "KAP total", "Gy·m²", "XA"),
    (C.RP_DOSE_TOTAL, "Ka,r total", "Gy", "XA"),
    (C.FLUORO_DAP_TOTAL, "Fluoroscopy KAP total", "Gy·m²", "XA"),
    (C.FLUORO_RP_DOSE_TOTAL, "Fluoroscopy Ka,r total", "Gy", "XA"),
    (C.TOTAL_FLUORO_TIME, "Total fluoroscopy time", "s", "XA"),
    (C.PRIMARY_ANGLE, "Primary angle", "deg", "XA"),
    (C.SECONDARY_ANGLE, "Secondary angle", "deg", "XA"),
    (C.PULSE_RATE, "Pulse rate", "pulse/s", "XA"),
    (C.SOURCE_DETECTOR, "Source-detector distance", "mm", "XA"),
    (C.FIELD_AREA, "Collimated field area", "m²", "XA"),
    (C.KVP, "kVp", "kV", ""),
    (C.TUBE_CURRENT, "Tube current", "mA", ""),
    (C.EXPOSURE_TIME, "Exposure time", "ms", ""),
    (C.ACQUISITION_PROTOCOL, "Acquisition protocol", "", ""),
    (C.TARGET_REGION, "Target region", "", ""),
]
TARGET_LABEL = {t[0]: t[1] for t in TARGETS}

_CACHE: dict = {"t": 0.0, "map": {}}


def load(db: Session) -> list[dict]:
    row = db.get(AppSetting, KEY)
    try:
        return json.loads(row.value) if row and row.value else []
    except ValueError:
        return []


def save(db: Session, items: list[dict], user: str | None) -> None:
    row = db.get(AppSetting, KEY) or AppSetting(key=KEY)
    row.value = json.dumps(items)
    row.updated_by, row.updated_at = user, datetime.now().replace(microsecond=0)
    db.add(row)
    invalidate()


def as_map(items: list[dict]) -> dict:
    return {(i.get("scheme", ""), i["code"]): i["target"] for i in items if i.get("code") and i.get("target")}


def current_map(db: Session, ttl: float = 30.0) -> dict:
    """Alias map for the parser, cached briefly so the DICOM receiver does not read settings per object."""
    if time.monotonic() - _CACHE["t"] > ttl:
        _CACHE["map"], _CACHE["t"] = as_map(load(db)), time.monotonic()
    return _CACHE["map"]


def invalidate() -> None:
    _CACHE["t"] = 0.0


def split_key(key: str) -> tuple[str, str]:
    scheme, _, code = key.partition(":")
    return ("" if scheme == "?" else scheme), code


def add(db: Session, key: str, target: str, meaning: str | None, note: str | None, user: str | None) -> dict:
    if target not in TARGET_LABEL:
        raise ValueError("Pick a standard field to map to")
    if key.startswith("PRIV:"):
        raise ValueError("Private header tags cannot be aliased; they are kept as extra fields for charts")
    scheme, code = split_key(key)
    if not code:
        raise ValueError("No code given")
    items = [i for i in load(db) if not (i.get("scheme", "") == scheme and i["code"] == code)]
    item = {"scheme": scheme, "code": code, "target": target, "meaning": (meaning or "")[:128],
            "note": (note or "")[:300], "by": user, "at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    items.append(item)
    save(db, items, user)
    return item


def remove(db: Session, key: str, user: str | None) -> None:
    scheme, code = split_key(key)
    save(db, [i for i in load(db) if not (i.get("scheme", "") == scheme and i["code"] == code)], user)
