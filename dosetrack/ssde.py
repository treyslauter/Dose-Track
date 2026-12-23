"""Size-specific dose estimates (SSDE) for CT.

Patient size comes from, in order of preference:
  1. the RDSR itself (Water Equivalent Diameter, TID 10013 rows 113980/113981), or the scanner's
     Derived Effective Diameter / lateral + AP dimensions (113933, 113931, 113932);
  2. an axial CT image of the exam (AAPM Report 220 water-equivalent diameter), either forwarded by PACS to
     the DICOM receiver or retrieved on demand with C-GET / C-MOVE. Pixel data is used to compute the
     diameter and then discarded; images are never archived.

Conversion factors:
  * Body exams, 32 cm phantom: AAPM Report 204/220,  f = 3.704369 * exp(-0.03671937 * D)
  * Body exams, 16 cm phantom: AAPM Report 204,      f = 1.874799 * exp(-0.03871313 * D)
  * Head exams, 16 cm phantom: AAPM Report 293,      f = 1.9852   * exp(-0.0486    * D)
  D is the water-equivalent (or effective) diameter in cm. Report 204 fits are valid for roughly 8-45 cm,
  so D is clamped to that range.
"""

from __future__ import annotations

import logging
import math
from collections import deque

from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .dosimetry import is_head_region
from .models import IrradiationEvent, Study

log = logging.getLogger(__name__)

CT_IMAGE_STORAGE = "1.2.840.10008.5.1.4.1.1.2"
ENHANCED_CT_IMAGE_STORAGE = "1.2.840.10008.5.1.4.1.1.2.1"
CT_IMAGE_CLASSES = {CT_IMAGE_STORAGE, ENHANCED_CT_IMAGE_STORAGE}

D_MIN, D_MAX = 8.0, 45.0


def conversion_factor(d_cm: float, phantom: str | None, head_exam: bool) -> float | None:
    if d_cm is None or d_cm <= 0:
        return None
    d = min(max(d_cm, D_MIN), D_MAX)
    if phantom == "head" or (phantom is None and head_exam):
        if head_exam:
            return 1.9852 * math.exp(-0.0486 * d)  # AAPM Report 293
        return 1.874799 * math.exp(-0.03871313 * d)  # AAPM Report 204, 16 cm
    return 3.704369 * math.exp(-0.03671937 * d)  # AAPM Report 204/220, 32 cm


def ssde(ctdivol_mgy: float | None, d_cm: float | None, phantom: str | None, head_exam: bool) -> float | None:
    if ctdivol_mgy is None:
        return None
    f = conversion_factor(d_cm, phantom, head_exam)
    return round(ctdivol_mgy * f, 2) if f else None


def _event_is_head(ev: IrradiationEvent) -> bool:
    return is_head_region(ev.target_region, ev.protocol, ev.phantom)


def apply_ssde(study: Study) -> None:
    """Fill calculated SSDE on CT events that have a size but no scanner-reported SSDE; update study totals."""
    if study.modality != "CT":
        return
    for ev in study.events:
        if ev.ssde_mgy is not None and ev.ssde_source in (None, "rdsr"):
            ev.ssde_source = "rdsr"
            continue
        d = ev.wed_cm
        if d is None and study.wed_cm is not None:
            # study-level size (from an image) applies to events of the same body part as that image
            head_img = (study.wed_source or "").endswith("head")
            if head_img == _event_is_head(ev):
                d = study.wed_cm
        val = ssde(ev.ctdivol_mgy, d, ev.phantom, _event_is_head(ev))
        if val is not None:
            ev.ssde_mgy = val
            ev.ssde_source = "calculated"
            if ev.wed_cm is None:
                ev.wed_cm = d
    vals = [e.ssde_mgy for e in study.events if e.ssde_mgy is not None and not e.is_monitoring]
    study.ssde_max_mgy = max(vals) if vals else None
    if study.wed_cm is None:
        sizes = [e.wed_cm for e in study.events if e.wed_cm]
        if sizes:
            study.wed_cm = round(max(sizes), 1)
            study.wed_source = "rdsr"


# ----------------------------------------------------------------------------- water-equivalent diameter


def wed_from_dataset(ds: Dataset, threshold_hu: float = -500.0) -> float | None:
    """AAPM Report 220 water-equivalent diameter (cm) of the patient in one axial CT slice.

    Aw = sum over patient pixels of (HU/1000 + 1) * pixel area; Dw = 2 * sqrt(Aw / pi).
    The patient is the largest connected region above the threshold, which drops the table and
    other separate objects. Pixels are block-averaged to <=128x128 first for speed.
    """
    import numpy as np

    try:
        arr = ds.pixel_array.astype("float32")
    except Exception as e:
        log.warning("Cannot decode CT pixel data for WED: %s", e)
        return None
    if arr.ndim != 2:
        arr = arr.reshape(-1, *arr.shape[-2:])[arr.shape[0] // 2] if arr.ndim == 3 else None
        if arr is None:
            return None
    slope = float(ds.get("RescaleSlope", 1) or 1)
    intercept = float(ds.get("RescaleIntercept", -1024) if ds.get("RescaleIntercept") is not None else -1024)
    hu = arr * slope + intercept
    ps = ds.get("PixelSpacing") or [1.0, 1.0]
    pr, pc = float(ps[0]) / 10, float(ps[1]) / 10  # cm

    k = max(1, int(math.ceil(max(hu.shape) / 128)))
    h, w = (hu.shape[0] // k) * k, (hu.shape[1] // k) * k
    small = hu[:h, :w].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    mask = small > threshold_hu
    largest = _largest_component(mask)
    if largest is None:
        return None
    rel = np.clip(small / 1000.0 + 1.0, 0, None)
    aw = float(rel[largest].sum()) * (pr * k) * (pc * k)
    if aw <= 0:
        return None
    return round(2 * math.sqrt(aw / math.pi), 1)


def _largest_component(mask):
    import numpy as np

    labels = np.zeros(mask.shape, dtype=np.int32)
    best, best_n, cur = 0, 0, 0
    rows, cols = mask.shape
    for r0 in range(rows):
        for c0 in range(cols):
            if not mask[r0, c0] or labels[r0, c0]:
                continue
            cur += 1
            n = 0
            q = deque([(r0, c0)])
            labels[r0, c0] = cur
            while q:
                r, c = q.popleft()
                n += 1
                for rr, cc in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                    if 0 <= rr < rows and 0 <= cc < cols and mask[rr, cc] and not labels[rr, cc]:
                        labels[rr, cc] = cur
                        q.append((rr, cc))
            if n > best_n:
                best, best_n = cur, n
    return labels == best if best else None


def image_is_head(ds: Dataset) -> bool:
    txt = " ".join(str(ds.get(k, "") or "") for k in ("BodyPartExamined", "SeriesDescription", "ProtocolName"))
    return is_head_region(txt, None, None)


def ingest_ct_image(session: Session, ds: Dataset, source: str = "image") -> tuple[str, str]:
    """Use one CT image of a study: water-equivalent and effective diameter (size) and global noise (image
    quality). Pixels are measured and discarded; only a reduced picture of the localizer is kept (anatomy.py)."""
    from . import ecqm, imagequality
    from .organdose import update_study as _organ

    from . import anatomy

    uid = str(ds.get("StudyInstanceUID", ""))
    studies = session.scalars(select(Study).where(Study.study_instance_uid == uid, Study.modality == "CT")).all()
    if not studies:
        return "ignored", "No CT dose report for this study yet"
    if anatomy.is_localizer(ds):
        msg = None
        for st in studies:
            msg = anatomy.ingest_localizer(st, ds) or msg
            _organ(st)
        session.flush()
        return ("stored", msg + f"; applied to {len(studies)} study(ies)") if msg else (
            "error", "Could not read the localizer geometry")
    from .pacs import ANATOMY_ONLY

    diagnostic = imagequality.is_diagnostic_image(ds)
    sop = str(ds.get("SOPInstanceUID", ""))
    measure = diagnostic and sop not in ANATOMY_ONLY  # series end slices: position and centring only
    ANATOMY_ONLY.discard(sop)
    d = wed_from_dataset(ds) if measure else None
    ed = imagequality.effective_diameter_from_dataset(ds) if measure else None
    noise = imagequality.global_noise_from_dataset(ds) if measure else None
    cen = anatomy.centering_from_dataset(ds) if diagnostic else None
    if d is None and noise is None and cen is None:
        return "error", "Could not measure size or noise on this image"
    part = "head" if image_is_head(ds) else "body"
    parts = []
    for st in studies:
        size_changed = False
        # don't let an image override a size reported by the scanner itself or entered by a physicist
        if d is not None and (st.wed_source is None or st.wed_source.startswith("image")) and (
                st.wed_source is None or st.wed_source == f"image-{part}" or part == "body"):
            if st.wed_cm != d:
                previous = st.wed_cm
                st.wed_cm = d
                st.wed_source = f"image-{part}"
                for ev in st.events:
                    if ev.ssde_source == "calculated" and (ev.wed_cm is None or ev.wed_cm == previous):
                        ev.ssde_mgy, ev.ssde_source, ev.wed_cm = None, None, None
                size_changed = True
        if ed is not None and st.effective_diameter_source in (None, f"image-{part}") and \
                (st.effective_diameter_source is None or st.effective_diameter_cm is None or part == "body"):
            st.effective_diameter_cm, st.effective_diameter_source = ed, f"image-{part}"
        if measure:
            imagequality.record_image(st, ds, noise)
        if diagnostic:
            anatomy.record_image_z(st, ds)
            if cen is not None:
                anatomy.add_centering(st, cen)
        if size_changed:
            apply_ssde(st)
        _organ(st)  # scan range, centring or size may have changed
        ecqm.update_study(st, session)
    session.flush()
    if d is not None:
        parts.append(f"water-equivalent diameter {d} cm ({part})")
    if noise is not None:
        parts.append(f"noise {noise} HU")
    if cen is not None:
        parts.append(f"centre {cen['vertical_cm']:+.1f} cm vertical")
    return "stored", "Measured " + ", ".join(parts) + f"; applied to {len(studies)} study(ies)"


# ----------------------------------------------------------------------------- physicist size corrections

SIZE_FIELDS = {
    "body_wed_cm": "Body water-equivalent diameter (cm)",
    "lateral_cm": "Body lateral width (cm)",
    "ap_cm": "Body AP thickness (cm)",
    "effective_diameter_cm": "Body effective diameter (cm)",
    "head_wed_cm": "Head water-equivalent diameter (cm)",
    "weight_kg": "Patient weight (kg)",
    "age_years": "Patient age (years)",
    "height_cm": "Patient height (cm): positions organs along the body",
}


def clean_size_overrides(raw: dict) -> dict:
    out: dict = {}
    limits = {"body_wed_cm": (6, 60), "lateral_cm": (6, 70), "ap_cm": (5, 60), "effective_diameter_cm": (6, 60),
              "head_wed_cm": (6, 25), "weight_kg": (0.5, 300), "age_years": (0, 120), "height_cm": (40, 230)}
    for k, (lo, hi) in limits.items():
        v = raw.get(k)
        if v in (None, ""):
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{SIZE_FIELDS[k]}: not a number")
        if not lo <= f <= hi:
            raise ValueError(f"{SIZE_FIELDS[k]}: must be between {lo} and {hi}")
        out[k] = f
    if ("lateral_cm" in out) != ("ap_cm" in out):
        raise ValueError("Enter both the lateral width and the AP thickness, or neither")
    return out


def body_diameter(ov: dict) -> tuple[float | None, str | None]:
    """Body size from the corrections, best first: WED, effective diameter, sqrt(lateral x AP) (AAPM 204)."""
    if ov.get("body_wed_cm"):
        return ov["body_wed_cm"], "water-equivalent diameter"
    if ov.get("effective_diameter_cm"):
        return ov["effective_diameter_cm"], "effective diameter"
    if ov.get("lateral_cm") and ov.get("ap_cm"):
        return round(math.sqrt(ov["lateral_cm"] * ov["ap_cm"]), 1), "effective diameter from lateral and AP"
    return None, None


def snapshot_size(study: Study) -> dict:
    return {"wed_cm": study.wed_cm, "wed_source": study.wed_source, "ssde_max_mgy": study.ssde_max_mgy,
            "weight_kg": study.patient_weight_kg, "age_years": study.patient_age_years,
            "height_m": study.patient_height_m, "height_source": study.height_source,
            "effective_dose_msv": study.effective_dose_msv,
            "effective_dose_icrp103_msv": study.effective_dose_icrp103_msv,
            "effective_diameter_cm": study.effective_diameter_cm,
            "effective_diameter_source": study.effective_diameter_source,
            "events": {str(e.id): [e.wed_cm, e.ssde_mgy, e.ssde_source] for e in study.events}}


def apply_size_overrides(study: Study, ov: dict) -> None:
    """Recalculate every series' SSDE with the corrected patient size (scanner-reported SSDE included)."""
    if ov.get("weight_kg") is not None:
        study.patient_weight_kg = ov["weight_kg"]
    if ov.get("age_years") is not None:
        study.patient_age_years = ov["age_years"]
    if ov.get("height_cm") is not None:
        study.patient_height_m, study.height_source = round(ov["height_cm"] / 100, 3), "manual"
    body, _ = body_diameter(ov)
    head = ov.get("head_wed_cm")
    for ev in study.events:
        d = head if _event_is_head(ev) else body
        if d is None:
            continue
        val = ssde(ev.ctdivol_mgy, d, ev.phantom, _event_is_head(ev))
        ev.wed_cm, ev.ssde_mgy, ev.ssde_source = d, val, "manual"
    if body or head:
        study.wed_cm = body or head
        study.wed_source = "manual"
    if ov.get("effective_diameter_cm"):
        study.effective_diameter_cm, study.effective_diameter_source = ov["effective_diameter_cm"], "manual"
    elif ov.get("lateral_cm") and ov.get("ap_cm"):
        study.effective_diameter_cm = round(math.sqrt(ov["lateral_cm"] * ov["ap_cm"]), 1)
        study.effective_diameter_source = "manual"
    vals = [e.ssde_mgy for e in study.events if e.ssde_mgy is not None and not e.is_monitoring]
    study.ssde_max_mgy = max(vals) if vals else None


def restore_size(study: Study) -> None:
    orig = study.size_original or {}
    evs = orig.get("events", {})
    for ev in study.events:
        if str(ev.id) in evs:
            ev.wed_cm, ev.ssde_mgy, ev.ssde_source = evs[str(ev.id)]
        elif ev.ssde_source == "manual":
            ev.wed_cm, ev.ssde_mgy, ev.ssde_source = None, None, None
    for k, attr in (("wed_cm", "wed_cm"), ("wed_source", "wed_source"), ("weight_kg", "patient_weight_kg"),
                    ("age_years", "patient_age_years"), ("height_m", "patient_height_m"), ("height_source", "height_source"),
                    ("effective_diameter_cm", "effective_diameter_cm"),
                    ("effective_diameter_source", "effective_diameter_source")):
        if k in orig:
            setattr(study, attr, orig[k])
    apply_ssde(study)
