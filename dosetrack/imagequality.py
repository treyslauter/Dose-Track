"""CT image quality: global noise, effective diameter from images, and noise reference levels per protocol.

Global noise (GN)
  Method after Christianson O, et al. "Automated technique to measure noise in clinical CT examinations."
  AJR 2015;205:W93-W99, which is the method the CMS1074 measure developers cite:
    1. a local noise map: the standard deviation of HU in a small square kernel (about 6 mm) around every pixel;
    2. keep pixels whose local mean is soft tissue (0 to 100 HU), which drops air, lung, bone and edges;
    3. the global noise of the image is the mode of the histogram of those local standard deviations.
  Per series the image values are averaged and normalised to a 3 mm slice:  N_3mm = N * sqrt(ST / 3 mm).
  The exam's global noise is the lowest series value (the best-quality series), as the CMS1074 developers
  describe (AAPM 2025 handouts, Ahmad and Wells). The measure's exact implementation (Alara Imaging) is not
  public, so values from DoseTrack are an independent estimate and can differ from the official software.

Pixels are used to compute the values and then discarded; images are never stored.
"""

from __future__ import annotations

import logging
import math
import statistics
from datetime import datetime, timedelta

from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ProtocolMapping, StandardProtocol, Study

log = logging.getLogger(__name__)

KERNEL_MM = 6.0
SOFT_TISSUE_HU = (0.0, 100.0)
REFERENCE_SLICE_MM = 3.0
NOISE_TOLERANCE = 0.20  # +/-20 % around the reference level, like a target-noise tolerance band

# Words that mark a non-diagnostic series. "dose" and "screen" alone are NOT used: they would drop "LOW DOSE
# CHEST" and "LUNG SCREENING" series, i.e. exactly the low-dose exams whose noise and size CMS1074 needs.
_NON_DIAGNOSTIC = ("scout", "topo", "locali", "surview", "scanogram", "dose report", "dose info", "dose summary",
                   "dose sr", "patient protocol", "exam protocol", "report", "screen save", "screen capture",
                   "screensave", "secondary capture", "mip", "3d", "vr ", "monitor", "bolus", "tracking",
                   "smartprep", "surestart", "sure start", "premon", "test bolus", "test inj", "timing bolus")


def _hu(ds: Dataset):
    import numpy as np

    arr = ds.pixel_array.astype("float32")
    if arr.ndim == 3:
        arr = arr[arr.shape[0] // 2]
    if arr.ndim != 2:
        raise ValueError("not a 2-D image")
    slope = float(ds.get("RescaleSlope", 1) or 1)
    icpt = ds.get("RescaleIntercept")
    intercept = float(icpt) if icpt is not None else -1024.0
    return np.asarray(arr * slope + intercept, dtype="float64")


def _box_mean(a, k: int):
    """Mean over a k x k window (valid region, same-size output with edges set to nan)."""
    import numpy as np

    c = np.cumsum(np.cumsum(np.pad(a, ((1, 0), (1, 0))), axis=0), axis=1)
    s = c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]
    out = np.full(a.shape, np.nan)
    o = k // 2
    out[o:o + s.shape[0], o:o + s.shape[1]] = s / (k * k)
    return out


def global_noise_from_dataset(ds: Dataset) -> float | None:
    """Global noise (HU) of one CT image: mode of local SDs in soft tissue. Not slice-normalised."""
    import numpy as np

    try:
        hu = _hu(ds)
    except Exception as e:
        log.warning("Cannot decode CT pixel data for noise: %s", e)
        return None
    ps = ds.get("PixelSpacing") or [0.7, 0.7]
    px = float(ps[0]) or 0.7
    k = max(3, int(round(KERNEL_MM / px)))
    if k % 2 == 0:
        k += 1
    mean = _box_mean(hu, k)
    sq = _box_mean(hu * hu, k)
    var = np.clip(sq - mean * mean, 0, None)
    sd = np.sqrt(var)
    lo, hi = SOFT_TISSUE_HU
    sel = (mean >= lo) & (mean <= hi) & np.isfinite(sd)
    vals = sd[sel]
    if vals.size < 200:
        return None
    vals = vals[vals < 300]
    hist, edges = np.histogram(vals, bins=np.arange(0, 300.5, 0.5))
    smooth = np.convolve(hist, np.ones(5) / 5, mode="same")
    i = int(np.argmax(smooth))
    return round(float((edges[i] + edges[i + 1]) / 2), 1)


def effective_diameter_from_dataset(ds: Dataset) -> float | None:
    """AAPM Report 204 effective diameter sqrt(AP x lateral) (cm) of the patient outline in one axial image."""
    import numpy as np

    from .ssde import _largest_component

    try:
        hu = _hu(ds)
    except Exception:
        return None
    ps = ds.get("PixelSpacing") or [1.0, 1.0]
    pr, pc = float(ps[0]) / 10, float(ps[1]) / 10
    k = max(1, int(math.ceil(max(hu.shape) / 128)))
    h, w = (hu.shape[0] // k) * k, (hu.shape[1] // k) * k
    small = hu[:h, :w].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    body = _largest_component(small > -500)
    if body is None:
        return None
    rows = np.where(body.any(axis=1))[0]
    cols = np.where(body.any(axis=0))[0]
    ap = (rows[-1] - rows[0] + 1) * pr * k
    lat = (cols[-1] - cols[0] + 1) * pc * k
    return round(math.sqrt(ap * lat), 1)


def is_diagnostic_image(ds: Dataset) -> bool:
    itype = [str(x).upper() for x in (ds.get("ImageType") or [])]
    if "LOCALIZER" in itype:
        return False
    desc = " ".join(str(ds.get(k, "") or "") for k in ("SeriesDescription", "ProtocolName")).lower()
    return not any(w in desc for w in _NON_DIAGNOSTIC)


def normalised(noise: float, slice_mm: float | None) -> float:
    st = slice_mm if slice_mm and slice_mm > 0 else REFERENCE_SLICE_MM
    return round(noise * math.sqrt(st / REFERENCE_SLICE_MM), 1)


def best_series_noise(series: dict) -> tuple[float | None, str | None]:
    best, best_uid = None, None
    for uid, s in (series or {}).items():
        if not s.get("n"):
            continue
        v = normalised(s["sum"] / s["n"], s.get("slice_mm"))
        if best is None or v < best:
            best, best_uid = v, uid
    return best, best_uid


def record_image(study: Study, ds: Dataset, noise: float | None) -> bool:
    """Add one image's noise to its series and update the study's global noise. Returns True if used."""
    if noise is None or not is_diagnostic_image(ds):
        return False
    uid = str(ds.get("SeriesInstanceUID", "") or "unknown")
    sop = str(ds.get("SOPInstanceUID", "") or "")
    series = dict(study.noise_series or {})
    s = dict(series.get(uid) or {"desc": str(ds.get("SeriesDescription", "") or "")[:64], "n": 0, "sum": 0.0,
                                 "sops": []})
    if sop and sop in s.get("sops", []):
        return False
    st = ds.get("SliceThickness")
    try:
        s["slice_mm"] = float(st) if st not in (None, "") else s.get("slice_mm")
    except (TypeError, ValueError):
        pass
    kern = ds.get("ConvolutionKernel")
    if kern:
        s["kernel"] = str(kern if isinstance(kern, str) else "\\".join(map(str, kern)))[:32]
    s["n"] += 1
    s["sum"] = round(s["sum"] + noise, 2)
    s["sops"] = (s.get("sops", []) + ([sop] if sop else []))[-50:]
    s["mean"] = round(s["sum"] / s["n"], 1)
    s["noise_3mm"] = normalised(s["mean"], s.get("slice_mm"))
    series[uid] = s
    study.noise_series = series
    study.global_noise_hu, _ = best_series_noise(series)
    return True


# ----------------------------------------------------------------------------- reference levels


def noise_status(study: Study) -> dict | None:
    """Compare the exam's global noise with its standard protocol's reference level."""
    sp = study.standard_protocol
    if study.global_noise_hu is None or sp is None or not sp.noise_ref_hu:
        return None
    ratio = study.global_noise_hu / sp.noise_ref_hu
    if ratio > 1 + NOISE_TOLERANCE:
        state, label = "high", "Noisier than the reference (image quality may be too low)"
    elif ratio < 1 - NOISE_TOLERANCE:
        state, label = "low", "Less noisy than the reference (dose may be higher than needed)"
    else:
        state, label = "ok", "Within the reference range"
    return {"ref": sp.noise_ref_hu, "ratio": round(ratio, 2), "state": state, "label": label,
            "lo": round(sp.noise_ref_hu * (1 - NOISE_TOLERANCE), 1),
            "hi": round(sp.noise_ref_hu * (1 + NOISE_TOLERANCE), 1)}


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    if len(vals) == 1:
        return vals[0]
    pos = (len(vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(vals) - 1)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo), 1)


def protocol_quality(session: Session, days: int = 365) -> list[dict]:
    """Noise and dose per standard CT protocol: medians, spread, reference level and exams outside it."""
    since = datetime.now() - timedelta(days=days)
    rows = session.execute(
        select(Study, StandardProtocol)
        .join(ProtocolMapping, Study.protocol_mapping_id == ProtocolMapping.id)
        .join(StandardProtocol, ProtocolMapping.standard_protocol_id == StandardProtocol.id)
        .where(Study.modality == "CT", Study.study_datetime >= since,
               ProtocolMapping.status.in_(("approved", "auto")))
    ).all()
    groups: dict[int, dict] = {}
    for st, sp in rows:
        g = groups.setdefault(sp.id, {"sp": sp, "noise": [], "ssde": [], "dlp": [], "n": 0, "high": 0, "low": 0,
                                      "devices": {}})
        g["n"] += 1
        if st.global_noise_hu is not None:
            g["noise"].append(st.global_noise_hu)
            dev = st.device.label if st.device else "?"
            g["devices"].setdefault(dev, []).append(st.global_noise_hu)
            if sp.noise_ref_hu:
                r = st.global_noise_hu / sp.noise_ref_hu
                g["high"] += r > 1 + NOISE_TOLERANCE
                g["low"] += r < 1 - NOISE_TOLERANCE
        if st.ssde_max_mgy is not None:
            g["ssde"].append(st.ssde_max_mgy)
        if st.dlp_total_mgycm is not None:
            g["dlp"].append(st.dlp_total_mgycm)
    out = []
    for g in groups.values():
        sp = g["sp"]
        out.append({
            "id": sp.id, "name": sp.name, "n": g["n"], "n_noise": len(g["noise"]),
            "noise_p25": _pct(g["noise"], .25), "noise_median": _pct(g["noise"], .5),
            "noise_p75": _pct(g["noise"], .75), "ssde_median": _pct(g["ssde"], .5),
            "dlp_median": _pct(g["dlp"], .5), "ref": sp.noise_ref_hu, "ref_source": sp.noise_ref_source,
            "high": g["high"], "low": g["low"],
            "devices": sorted(((d, _pct(v, .5), len(v)) for d, v in g["devices"].items()), key=lambda x: x[0]),
        })
    out.sort(key=lambda r: (-r["n_noise"], r["name"]))
    return out


def set_reference_from_median(session: Session, sp: StandardProtocol, days: int = 365, min_n: int = 10) -> float | None:
    vals = [v for (v,) in session.execute(
        select(Study.global_noise_hu)
        .join(ProtocolMapping, Study.protocol_mapping_id == ProtocolMapping.id)
        .where(ProtocolMapping.standard_protocol_id == sp.id, ProtocolMapping.status.in_(("approved", "auto")),
               Study.global_noise_hu.isnot(None), Study.study_datetime >= datetime.now() - timedelta(days=days)))]
    if len(vals) < min_n:
        return None
    sp.noise_ref_hu = round(statistics.median(vals), 1)
    sp.noise_ref_source = f"Facility median of {len(vals)} exams ({datetime.now():%Y-%m-%d})"
    return sp.noise_ref_hu
