"""Patient anatomy for CT organ dose (v0.8): localizer outline, where each series was scanned on the body,
patient height and patient centring.

Scan range on the anatomy
  Every CT series is placed on the patient as "cm below the top of the head" (vertex), which is how the organ
  dose model (organdose.py) positions organs. The irradiated range comes from the RDSR (Top / Bottom Z Location
  of Scanning Length, DICOM codes 113897 / 113898, falling back to the reconstructable volume 113895 / 113896),
  in the patient frame of reference where +z points to the head. The top of the head is found on the
  localizer (CT scout / topogram / surview) pulled from PACS:
    1. vertex visible on the localizer (body ends with air beyond it)        -> confidence "high";
    2. shoulders visible (frontal localizer: neck, then the width jumps to the shoulders) -> the vertex is put
       SHOULDER_BELOW_VERTEX_CM x (height / reference height) above the shoulder line -> "medium";
    3. neither: the series is placed on the reference range for its body region (as v0.7 did)  -> "low".
  A physicist can move or resize any series' range on the study page; the change is logged and the automatic
  values are kept, so "Restore automatic" undoes it.

Localizer outline
  Kept permanently: the body width (frontal view) or thickness (lateral view) per centimetre along z, and the
  landmarks. Since v0.18 a reduced 8-bit picture of the localizer (about 1.25 mm pixels, no header) is also kept
  for localizer_keep_days, so the scan range is drawn on the patient's own topogram. It is placed by its own z
  positions, the same frame the dose report's scan positions use. Turn it off with DOSETRACK_KEEP_LOCALIZERS=false.
  Without a localizer picture the range is drawn on a phantom (see phantom.py).

Patient centring (miscentring)
  Measured on the axial slices already sampled for size and noise: the attenuation-weighted centre of the
  patient relative to the scanner isocentre. The isocentre is DICOM Data Collection Center (Patient)
  (0018,9313) when the image has it; otherwise x = y = 0 of the patient coordinate system, which is the
  isocentre on GE, Siemens, Canon and Philips scanners. Positive "vertical" = patient centre below isocentre.

  Correction applied to organ dose: bowtie-filter mismatch raises the dose to peripheral tissue at a given
  tube current. Measured on a 32 cm CTDI phantom (GE LightSpeed VCT), peripheral / surface CTDI rose
  12-18 % at 3 cm and 41-49 % at 6 cm off-centre (Li et al., AJR 2007;188:547-52; Toth et al., Med Phys
  2007;34:3093-101: 18 % and 41 %; Habibzadeh et al., Phys Med 2012;28:191-9: 13.5 / 33.3 / 51.1 % at
  2 / 4 / 6 cm). DoseTrack multiplies peripheral organs (skin, breast, thyroid, eye lens, salivary glands,
  testes) by 1.00 / 1.15 / 1.45 at 0 / 3 / 6 cm radial offset (linear between, held at 1.45 beyond 6 cm) and
  leaves central organs unchanged.
  The tube-current part of the miscentring effect (automatic exposure control reading a magnified or minified
  localizer, up to +38 % for an adult 6 cm low with a PA scout: Kaasalainen et al., AJR 2014;203:123-30) is
  already in the RDSR's CTDIvol and therefore in SSDE, so it is not applied again. SSDE itself is not
  corrected: published SSDE miscentring corrections (Terashima 2019, Kuriyama 2020) correct sizes measured on
  the localizer, whereas DoseTrack measures size on axial images, which are not magnified.
  Flags for technologist feedback: 2 cm or more off-centre (Saltybaeva & Alkadhi, Med Phys 2017;44:5697-704:
  organ dose changes stay under 7 % within 2 cm and reach about 20 % beyond 4 cm), "warning" at 4 cm or more.
"""

from __future__ import annotations

import math
from datetime import datetime

from pydicom.dataset import Dataset

H_REF_CM = {"M": 176.0, "F": 163.0}  # ICRP Publication 89 reference adult statures
SHOULDER_BELOW_VERTEX_CM = 26.0  # reference adult (male); scaled by height
CENTER_NOTICE_CM, CENTER_WARN_CM = 2.0, 4.0
PERIPHERAL_ORGANS = {"skin", "breast", "thyroid", "eye_lens", "eyes", "salivary_glands", "testes"}
_MISCENTER_POINTS = [(0.0, 1.0), (3.0, 1.15), (6.0, 1.45)]
CENTERING_SOURCES = ("Li J et al. AJR 2007;188:547-52; Toth T et al. Med Phys 2007;34:3093-101; Habibzadeh MA et al. "
                     "Phys Med 2012;28:191-9; Kaasalainen T et al. AJR 2014;203:123-30; Saltybaeva N, Alkadhi H. "
                     "Med Phys 2017;44:5697-704")


def ref_height(sex: str | None) -> float:
    return H_REF_CM.get((sex or "").upper()[:1], (H_REF_CM["M"] + H_REF_CM["F"]) / 2)


def height_scale(height_cm: float | None, sex: str | None) -> float:
    """Patient height / reference height, limited to a plausible range (children are scaled too)."""
    if not height_cm or not 40 <= height_cm <= 230:
        return 1.0
    return height_cm / ref_height(sex)


def miscentering_factor(offset_cm: float | None) -> float:
    """Peripheral-organ dose factor for a radial offset from isocentre (see module docstring)."""
    if not offset_cm:
        return 1.0
    r = min(abs(offset_cm), _MISCENTER_POINTS[-1][0])
    for (x0, y0), (x1, y1) in zip(_MISCENTER_POINTS, _MISCENTER_POINTS[1:]):
        if r <= x1:
            return round(y0 + (y1 - y0) * (r - x0) / (x1 - x0), 4)
    return _MISCENTER_POINTS[-1][1]


# ----------------------------------------------------------------------------- localizer


def _otsu(values) -> float:
    import numpy as np

    hist, edges = np.histogram(values, bins=256)
    p = hist.astype(float) / max(hist.sum(), 1)
    w = np.cumsum(p)
    mu = np.cumsum(p * (edges[:-1] + edges[1:]) / 2)
    mt = mu[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        sb = (mt * w - mu) ** 2 / (w * (1 - w))
    i = int(np.nanargmax(sb))
    return float(edges[i + 1])


def is_localizer(ds: Dataset) -> bool:
    itype = [str(x).upper() for x in (ds.get("ImageType") or [])]
    if "LOCALIZER" in itype:
        return True
    desc = " ".join(str(ds.get(k, "") or "") for k in ("SeriesDescription", "ProtocolName")).lower()
    return any(w in desc for w in ("scout", "topogram", "surview", "scanogram", "localizer", "localiser"))


def analyze_localizer(ds: Dataset) -> dict | None:
    """Outline and landmarks from one localizer image. Returns None if its geometry is unusable."""
    import numpy as np

    iop = ds.get("ImageOrientationPatient")
    ipp = ds.get("ImagePositionPatient")
    ps = ds.get("PixelSpacing")
    if not iop or not ipp or not ps:
        return None
    rdir = np.array([float(v) for v in iop[:3]])  # direction of increasing column index
    cdir = np.array([float(v) for v in iop[3:6]])  # direction of increasing row index
    # z must run along the rows (top to bottom of the image) for a standard localizer
    if abs(cdir[2]) < 0.9:
        return None
    view = "frontal" if abs(rdir[0]) > 0.9 else ("lateral" if abs(rdir[1]) > 0.9 else None)
    if view is None:
        return None
    try:
        arr = ds.pixel_array.astype("float64")
    except Exception:
        return None
    if arr.ndim == 3:
        arr = arr[0]
    row_mm, col_mm = float(ps[0]), float(ps[1])
    rows, cols = arr.shape
    if str(ds.get("PhotometricInterpretation", "")).upper() == "MONOCHROME1":
        arr = arr.max() - arr
    thr = _otsu(arr[np.isfinite(arr)].ravel())
    mask = arr > thr
    # width of the longest run of body pixels in each row (drops a lateral view's table band)
    widths = np.zeros(rows)
    for r in range(rows):
        m = mask[r]
        if not m.any():
            continue
        d = np.diff(np.concatenate(([0], m.astype(int), [0])))
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        widths[r] = (ends - starts).max() * col_mm / 10.0
    z0 = float(ipp[2])
    zs = z0 + np.arange(rows) * row_mm * cdir[2]  # patient z of each row (mm)
    body = widths > 4.0
    if not body.any():
        return None
    idx = np.where(body)[0]
    # +z end of the body: the head end. Is there air beyond it inside the image?
    head_end = idx[np.argmax(zs[idx])]
    air_rows = int(round(10.0 / row_mm))  # 1 cm of air needed
    beyond = range(head_end - air_rows, head_end) if cdir[2] < 0 else range(head_end + 1, head_end + 1 + air_rows)
    vertex_z = None
    if all(0 <= i < rows and not body[i] for i in beyond):
        vertex_z = float(zs[head_end])
    # profile every 1 cm from the head end down
    order = np.argsort(-zs)
    zs_sorted, w_sorted = zs[order], widths[order]
    prof = []
    z = float(zs_sorted[0])
    while z >= zs_sorted[-1]:
        sel = np.abs(zs_sorted - z) <= 5.0
        prof.append([round(z, 1), round(float(w_sorted[sel].mean()), 1)])
        z -= 10.0
    shoulder_z = _shoulder(prof) if view == "frontal" else None
    return {"view": view, "z_top_mm": round(float(zs.max()), 1), "z_bottom_mm": round(float(zs.min()), 1),
            "vertex_z_mm": None if vertex_z is None else round(vertex_z, 1),
            "shoulder_z_mm": shoulder_z, "profile": prof,
            "frame_uid": str(ds.get("FrameOfReferenceUID", "") or "") or None,
            "position": str(ds.get("PatientPosition", "") or "") or None}


LOCALIZER_PIXEL_MM = 1.25


def _box_blur(a, r: int):
    """Mean over a (2r+1) square, edges repeated (numpy only)."""
    import numpy as np

    for ax in (0, 1):
        n = a.shape[ax]
        c = np.cumsum(np.insert(np.pad(a, [(r, r) if i == ax else (0, 0) for i in (0, 1)], mode="edge"), 0, 0.0, axis=ax),
                      axis=ax)
        a = (np.take(c, range(2 * r + 1, n + 2 * r + 1), axis=ax) - np.take(c, range(n), axis=ax)) / (2 * r + 1)
    return a


def localizer_picture(ds: Dataset) -> dict | None:
    """The localizer as an 8-bit picture ready to show: reduced, head up, patient right (frontal) or front
    (lateral) on the viewer's left, with its edges in patient coordinates. None if it can't be placed or if the
    header says patient details are burned into the pixels."""
    import numpy as np

    iop, ipp, ps = ds.get("ImageOrientationPatient"), ds.get("ImagePositionPatient"), ds.get("PixelSpacing")
    if not iop or not ipp or not ps or str(ds.get("BurnedInAnnotation", "") or "").upper() == "YES":
        return None
    rdir, cdir = [float(v) for v in iop[:3]], [float(v) for v in iop[3:6]]
    axis = 0 if abs(rdir[0]) > 0.9 else (1 if abs(rdir[1]) > 0.9 else None)
    if axis is None or abs(cdir[2]) < 0.9:
        return None
    try:
        a = ds.pixel_array.astype("float32")
    except Exception:
        return None
    if a.ndim == 3:
        a = a[0]
    if a.ndim != 2:
        return None
    if str(ds.get("PhotometricInterpretation", "")).upper() == "MONOCHROME1":
        a = a.max() - a
    row_mm, col_mm = float(ps[0]), float(ps[1])
    ky, kx = max(1, round(LOCALIZER_PIXEL_MM / row_mm)), max(1, round(LOCALIZER_PIXEL_MM / col_mm))
    h, w = a.shape[0] // ky * ky, a.shape[1] // kx * kx
    if h < 16 or w < 16:
        return None
    small = a[:h, :w].reshape(h // ky, ky, w // kx, kx).mean(axis=(1, 3))
    # edges of the kept pixels in patient coordinates (ImagePositionPatient is the centre of the first pixel)
    z0 = float(ipp[2]) - cdir[2] * row_mm / 2
    z1 = z0 + cdir[2] * h * row_mm
    x0 = float(ipp[axis]) - rdir[axis] * col_mm / 2
    x1 = x0 + rdir[axis] * w * col_mm
    if z0 < z1:
        small = small[::-1]
    if x0 > x1:
        small = small[:, ::-1]
    # contrast: air black, dense bone white, with a little local contrast so ribs and spine show in thick parts
    thr = _otsu(small.ravel())
    body = small > thr
    if not body.any() or body.all():
        lo, hi = np.percentile(small, [1, 99.7])
    else:
        lo, hi = float(np.median(small[~body])), float(np.percentile(small[body], 99.7))
    n = np.clip((small - lo) / max(float(hi - lo), 1e-6), 0, 1.2)
    n = n + 0.6 * (n - _box_blur(n, max(2, round(15 / (row_mm * ky)))))
    pic = (np.clip(n, 0, 1) ** 0.9 * 255).astype("uint8")
    return {"pixels": pic, "z_top_mm": round(max(z0, z1), 1), "z_bottom_mm": round(min(z0, z1), 1),
            "left_mm": round(min(x0, x1), 1), "width_mm": round(abs(x1 - x0), 1)}


def keep_localizer_picture(study, ds: Dataset, view: str) -> None:
    """Store the picture for the scan-range panel; of several localizers of one view the longest is kept."""
    from .config import get_settings
    from .models import LocalizerImage
    from .screenocr import png_bytes

    if not get_settings().keep_localizers:
        return
    pic = localizer_picture(ds)
    if pic is None:
        return
    cur = next((i for i in study.localizer_images if i.view == view), None)
    if cur is not None and cur.z_top_mm - cur.z_bottom_mm > pic["z_top_mm"] - pic["z_bottom_mm"] + 5:
        return
    if cur is None:
        cur = LocalizerImage(view=view)
        study.localizer_images.append(cur)
    cur.png = png_bytes(pic.pop("pixels"))
    for k, v in pic.items():
        setattr(cur, k, v)


def purge_localizers(db) -> int:
    """Delete localizer pictures older than localizer_keep_days (landmarks and ranges stay)."""
    from datetime import timedelta

    from sqlalchemy import delete

    from .config import get_settings
    from .models import LocalizerImage

    s = get_settings()
    if s.keep_localizers and s.localizer_keep_days <= 0:
        return 0
    q = delete(LocalizerImage)
    if s.keep_localizers:
        q = q.where(LocalizerImage.received_at < datetime.now() - timedelta(days=s.localizer_keep_days))
    return db.execute(q.execution_options(synchronize_session=False)).rowcount or 0


def picture_vertex_z(study) -> float | None:
    """Patient z (mm) of the top of the head used to line the localizer picture up with the drawn ranges.

    The measured vertex when there is one. Otherwise the series sit on a reference range, and the picture is
    lined up with the longest series that has both scan positions and an automatic range."""
    vz = (study.anatomy or {}).get("vertex_z_mm")
    if vz is not None:
        return vz
    image_z = (study.anatomy or {}).get("image_z")
    best = None
    for ev in study.events:
        if ev.range_start_auto_cm is None or ev.is_monitoring:
            continue
        zt, zb = ev.z_top_mm, ev.z_bottom_mm
        if (zt is None or zb is None) and image_z:
            zt, zb = image_z
        if zt is None or zb is None:
            continue
        top, length = max(zt, zb), abs(zt - zb)
        if best is None or length > best[0]:
            best = (length, top + ev.range_start_auto_cm * 10.0)
    return best[1] if best else None


def _shoulder(prof: list) -> float | None:
    """Shoulder line on a frontal outline: going down from the head, a neck (narrow) followed within 25 cm by
    the shoulders (at least 85 % of the widest part of the outline)."""
    if len(prof) < 8:
        return None
    w = [p[1] for p in prof if p[1] > 0]
    if not w:
        return None
    wmax = max(w)
    neck_i = None
    for i, (_, wi) in enumerate(prof):
        if 0 < wi < 0.45 * wmax:
            neck_i = i
        if neck_i is not None and wi >= 0.85 * wmax and i - neck_i <= 25:
            return prof[i][0]
    return None


# ----------------------------------------------------------------------------- centring


def centering_from_dataset(ds: Dataset, threshold_hu: float = -500.0) -> dict | None:
    """Attenuation-weighted patient centre relative to isocentre on one axial slice, in cm."""
    import numpy as np

    from .ssde import _largest_component

    iop = ds.get("ImageOrientationPatient")
    ipp = ds.get("ImagePositionPatient")
    ps = ds.get("PixelSpacing")
    if not iop or not ipp or not ps:
        return None
    rdir = np.array([float(v) for v in iop[:3]])
    cdir = np.array([float(v) for v in iop[3:6]])
    if abs(rdir[2]) > 0.1 or abs(cdir[2]) > 0.1:  # not axial
        return None
    try:
        arr = ds.pixel_array.astype("float32")
    except Exception:
        return None
    if arr.ndim == 3:
        arr = arr[arr.shape[0] // 2]
    slope = float(ds.get("RescaleSlope", 1) or 1)
    icpt = ds.get("RescaleIntercept")
    hu = arr * slope + (float(icpt) if icpt is not None else -1024.0)
    k = max(1, int(math.ceil(max(hu.shape) / 128)))
    h, w = (hu.shape[0] // k) * k, (hu.shape[1] // k) * k
    small = hu[:h, :w].reshape(h // k, k, w // k, k).mean(axis=(1, 3))
    body = _largest_component(small > threshold_hu)
    if body is None:
        return None
    wgt = np.clip(small / 1000.0 + 1.0, 0, None) * body
    tot = float(wgt.sum())
    if tot <= 0:
        return None
    rr, cc = np.indices(small.shape)
    r_c = float((rr * wgt).sum() / tot) * k + (k - 1) / 2
    c_c = float((cc * wgt).sum() / tot) * k + (k - 1) / 2
    row_mm, col_mm = float(ps[0]), float(ps[1])
    p = np.array([float(v) for v in ipp]) + c_c * col_mm * rdir + r_c * row_mm * cdir
    iso = ds.get((0x0018, 0x9313))
    origin = "data collection centre"
    if iso is not None and getattr(iso, "value", None) is not None and len(iso.value) >= 2:
        ix, iy = float(iso.value[0]), float(iso.value[1])
    else:
        ix, iy, origin = 0.0, 0.0, "patient coordinate origin (assumed isocentre)"
    dx, dy = (p[0] - ix) / 10.0, (p[1] - iy) / 10.0  # +x patient left, +y posterior
    pos = str(ds.get("PatientPosition", "") or "HFS").upper()
    prone = pos.endswith("P")
    vertical = dy if not prone else -dy  # + = patient centre below isocentre (toward the table)
    return {"lateral_cm": round(dx, 2), "vertical_cm": round(vertical, 2), "origin": origin}


def add_centering(study, c: dict) -> None:
    cur = dict(study.centering or {})
    n = int(cur.get("n", 0))
    sx = cur.get("sum_lateral", 0.0) + c["lateral_cm"]
    sy = cur.get("sum_vertical", 0.0) + c["vertical_cm"]
    n += 1
    cur.update(n=n, sum_lateral=sx, sum_vertical=sy, lateral_cm=round(sx / n, 1), vertical_cm=round(sy / n, 1),
               origin=c["origin"])
    cur["radial_cm"] = round(math.hypot(cur["lateral_cm"], cur["vertical_cm"]), 1)
    study.centering = cur


def centering_flag(study) -> str | None:
    c = study.centering or {}
    v = c.get("vertical_cm")
    if v is None:
        return None
    r = c.get("radial_cm") or abs(v)
    if r >= CENTER_WARN_CM:
        return "warning"
    if r >= CENTER_NOTICE_CM:
        return "notice"
    return None


def centering_text(study) -> str | None:
    c = study.centering or {}
    v, x = c.get("vertical_cm"), c.get("lateral_cm")
    if v is None:
        return None
    parts = []
    if abs(v) >= 0.5:
        parts.append(f"{abs(v):.1f} cm {'below' if v > 0 else 'above'} isocentre")
    if x is not None and abs(x) >= 0.5:
        parts.append(f"{abs(x):.1f} cm to the patient's {'left' if x > 0 else 'right'}")
    return ", ".join(parts) or "centred"


# ----------------------------------------------------------------------------- mapping series onto the body


def _vertex(study) -> tuple[float | None, str, str]:
    loc = study.localizer or {}
    if loc.get("vertex_z_mm") is not None:
        return loc["vertex_z_mm"], "high", "top of the head found on the localizer"
    if loc.get("shoulder_z_mm") is not None:
        sex = study.patient.sex if study.patient else None
        hs = height_scale(_height_cm(study), sex)
        return (loc["shoulder_z_mm"] + SHOULDER_BELOW_VERTEX_CM * hs * 10.0, "medium",
                f"top of the head placed {SHOULDER_BELOW_VERTEX_CM * hs:.0f} cm above the shoulders seen on the "
                f"localizer")
    return None, "low", "no localizer landmark: series placed on the reference range for their body region"


def _height_cm(study) -> float | None:
    return study.patient_height_m * 100.0 if study.patient_height_m else None


def default_range(region: str, length_cm: float | None, sex: str | None, hs: float) -> tuple[float, float]:
    """Reference range (cm below vertex) for a body region, centred and resized to the scan length if known."""
    from .organdose import region_range_cm

    a, b = region_range_cm(region, sex, hs)
    if length_cm and length_cm > 0:
        mid = (a + b) / 2
        a, b = mid - length_cm / 2, mid + length_cm / 2
    return round(max(a, 0.0), 1), round(b, 1)


def map_ranges(study) -> None:
    """Fill each CT series' automatic range on the anatomy; physicist ranges are kept unless none exist."""
    from .organdose import event_regions

    if study.modality != "CT":
        return
    anat = dict(study.anatomy or {})
    vz, conf, why = _vertex(study)
    sex = study.patient.sex if study.patient else None
    hs = height_scale(_height_cm(study), sex)
    image_z = anat.get("image_z")  # [z_top, z_bottom] of the main reconstructed series, from sampled images
    sp = study.standard_protocol
    study_text = " ".join(filter(None, [sp.name if sp else None, study.study_description]))
    placed_from_z = 0
    measured = []
    for ev in study.events:
        acq = (ev.ct_acquisition_type or "").lower()
        if "constant angle" in acq or "localizer" in acq or (ev.ctdivol_mgy or 0) < 0.5:
            ev.range_start_auto_cm = ev.range_end_auto_cm = None  # the localizer itself
            continue
        zt, zb = ev.z_top_mm, ev.z_bottom_mm
        if (zt is None or zb is None) and image_z and not ev.is_monitoring and (ev.ctdivol_mgy or 0) >= 0.5:
            zt, zb = image_z
        if vz is not None and zt is not None and zb is not None:
            s, e = sorted(((vz - zt) / 10.0, (vz - zb) / 10.0))
            placed_from_z += 1
            measured.append(ev.id)
        else:
            regs, _ = event_regions(ev, study_text)
            if not regs:
                ev.range_start_auto_cm = ev.range_end_auto_cm = None
                continue
            region = "cap" if regs == ["chest", "abdpel"] else regs[0]
            length = ev.scanning_length_mm / 10.0 if ev.scanning_length_mm else None
            if zt is not None and zb is not None:
                length = abs(zt - zb) / 10.0
            s, e = default_range(region, length, sex, hs)
        ev.range_start_auto_cm, ev.range_end_auto_cm = round(s, 1), round(e, 1)
    if vz is not None and not placed_from_z:
        conf, why = "low", why + "; the dose report has no scan positions, so series use reference ranges"
    anat.update(vertex_z_mm=vz, confidence=conf, method=why, height_scale=round(hs, 3), measured_events=measured)
    manual = bool(anat.get("manual"))
    for ev in study.events:
        if not manual or ev.range_start_cm is None or ev.range_start_auto_cm is None:
            ev.range_start_cm, ev.range_end_cm = ev.range_start_auto_cm, ev.range_end_auto_cm
    study.anatomy = anat


def set_manual_ranges(study, ranges: dict[int, tuple[float, float]], user: str, reason: str | None) -> None:
    """Physicist correction of scan ranges (event id -> (start, end) cm below vertex). Logged; auto kept."""
    anat = dict(study.anatomy or {})
    before = {str(ev.id): [ev.range_start_cm, ev.range_end_cm] for ev in study.events}
    for ev in study.events:
        if ev.id in ranges:
            s, e = sorted(ranges[ev.id])
            ev.range_start_cm, ev.range_end_cm = round(max(s, 0.0), 1), round(e, 1)
    after = {str(ev.id): [ev.range_start_cm, ev.range_end_cm] for ev in study.events}
    log = list(anat.get("log") or [])
    log.append({"at": datetime.now().replace(microsecond=0).isoformat(sep=" "), "by": user,
                "reason": reason or None, "before": before, "after": after})
    anat.update(manual=True, log=log)
    study.anatomy = anat


def restore_auto_ranges(study, user: str) -> None:
    anat = dict(study.anatomy or {})
    before = {str(ev.id): [ev.range_start_cm, ev.range_end_cm] for ev in study.events}
    for ev in study.events:
        ev.range_start_cm, ev.range_end_cm = ev.range_start_auto_cm, ev.range_end_auto_cm
    log = list(anat.get("log") or [])
    log.append({"at": datetime.now().replace(microsecond=0).isoformat(sep=" "), "by": user,
                "reason": "restored automatic ranges", "before": before,
                "after": {str(ev.id): [ev.range_start_cm, ev.range_end_cm] for ev in study.events}})
    anat.update(manual=False, log=log)
    study.anatomy = anat


def ingest_localizer(study, ds: Dataset) -> str | None:
    """Store the outline and landmarks of a localizer on a study (frontal preferred over lateral)."""
    res = analyze_localizer(ds)
    if res is None:
        return None
    keep_localizer_picture(study, ds, res["view"])
    cur = study.localizer or {}
    if cur and cur.get("view") == "frontal" and res["view"] != "frontal":
        # keep the frontal outline; a lateral one can still supply a vertex the frontal lacked
        if cur.get("vertex_z_mm") is None and res.get("vertex_z_mm") is not None:
            cur = dict(cur, vertex_z_mm=res["vertex_z_mm"])
            study.localizer = cur
        return "lateral localizer measured (frontal outline kept)"
    if cur.get("vertex_z_mm") is not None and res.get("vertex_z_mm") is None:
        res["vertex_z_mm"] = cur["vertex_z_mm"]
    study.localizer = res
    lm = "top of head" if res.get("vertex_z_mm") is not None else (
        "shoulders" if res.get("shoulder_z_mm") is not None else "no landmark")
    return f"{res['view']} localizer outline measured ({lm})"


def record_image_z(study, ds: Dataset) -> None:
    """Track the z extent of the main reconstructed series from the slices sampled from it."""
    ipp = ds.get("ImagePositionPatient")
    if not ipp:
        return
    z = float(ipp[2])
    anat = dict(study.anatomy or {})
    series = dict(anat.get("series_z") or {})
    uid = str(ds.get("SeriesInstanceUID", "") or "?")
    lo, hi = series.get(uid, [z, z])
    series[uid] = [min(lo, z), max(hi, z)]
    anat["series_z"] = series
    # the series covering the longest z extent stands for the scanned range
    best = max(series.values(), key=lambda v: v[1] - v[0])
    anat["image_z"] = [best[1], best[0]] if best[1] - best[0] >= 20 else anat.get("image_z")
    study.anatomy = anat
