"""Peak skin dose (PSD) and skin dose maps for fluoroscopy, from RDSR irradiation-event geometry.

Method (in the spirit of openSkin / Johnson et al. 2011 and the NCRP 168 / AAPM TG-357 guidance):

* The patient is an elliptical cylinder (default 34 cm wide x 22 cm deep for a 73 kg adult; the
  semi-axes scale with sqrt(weight / 73 kg) when the weight is known), lying supine, head first.
  Coordinates follow DICOM patient axes: x to the patient's left, y posterior, z toward the head.
* The skin surface is unrolled into a grid: columns run around the trunk in 2.5 degree steps starting at the
  anterior midline, through the patient's left side, the back and the right side; rows are 1 cm along z.
* For each irradiation event the beam direction comes from the positioner primary angle (RAO-/LAO+) and
  secondary angle (CAU-/CRA+); the isocenter starts at the phantom centre and follows table movements
  relative to the first event. Source-to-isocenter defaults to 75 cm when the RDSR doesn't give it, and the
  interventional reference point is 15 cm from isocenter toward the source (IEC 60601-2-43).
* The field is square, its area at the reference point taken from KAP / Ka,r (which every RDSR provides);
  it diverges linearly with distance from the source.
* Every skin cell inside the field and facing the source receives
      Ka,r x (d_RP / d_cell)^2 x BSF x (mu_en/rho)tissue/air x table transmission
  with BSF 1.3, tissue/air ratio 1.06 and table+pad transmission 0.8 for beams entering from below.

This is an estimate for triage and follow-up planning. The app always labels it as such; with missing
geometry it falls back to stated defaults and reports how complete the geometry was.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .models import IrradiationEvent, SkinDoseMap, Study

METHOD_VERSION = "2"  # 2: per-unit Ka,r / KAP calibration factors

BSF = 1.3
F_TISSUE_AIR = 1.06
TABLE_TRANSMISSION = 0.8
DEFAULT_SID_ISO_CM = 75.0
RP_OFFSET_CM = 15.0
DEFAULT_A_CM = 17.0  # lateral semi-axis
DEFAULT_B_CM = 11.0  # AP semi-axis
REF_WEIGHT_KG = 73.0
DTHETA_DEG = 2.5
DZ_CM = 1.0
HALF_LENGTH_CM = 45.0  # map covers +/- 45 cm around the first event's isocenter
DEFAULT_FIELD_CM2 = 100.0


@dataclass
class SkinDoseResult:
    psd_gy: float | None
    grid_mgy: list[list[int]]
    z_top_cm: float
    dz_cm: float
    dtheta_deg: float
    a_cm: float
    b_cm: float
    peak_location: str | None
    events_used: int
    events_skipped: int
    geometry_complete: float | None
    notes: list[str] = field(default_factory=list)
    bsf: float = BSF
    table_transmission: float = TABLE_TRANSMISSION
    orientation: str = "HFS"
    head: bool = False


def _beam_dir(primary_deg: float, secondary_deg: float):
    """Unit vector from isocenter toward the image receptor (detector); the source is opposite."""
    a, b = math.radians(primary_deg), math.radians(secondary_deg)
    return (math.sin(a) * math.cos(b), -math.cos(a) * math.cos(b), math.sin(b))


def _location_label(theta_deg: float, z_cm: float, z_ref: float) -> str:
    t = theta_deg % 360
    names = [(22.5, "anterior"), (67.5, "left anterior-lateral"), (112.5, "left lateral"),
             (157.5, "left posterior-lateral"), (202.5, "posterior"), (247.5, "right posterior-lateral"),
             (292.5, "right lateral"), (337.5, "right anterior-lateral"), (360.1, "anterior")]
    side = next(n for lim, n in names if t < lim)
    dz = z_cm - z_ref
    if abs(dz) < 2:
        return f"{side}, at the first beam position"
    return f"{side}, {abs(dz):.0f} cm {'toward the head' if dz > 0 else 'toward the feet'} of the first beam position"


HEAD_A_CM, HEAD_B_CM = 7.8, 9.8  # adult head, 15.6 cm wide x 19.6 cm deep
_HEAD_WORDS = ("neuro", "cerebr", "brain", "head", "aneurysm", "carotid", "intracran", "stroke", "thrombectomy",
               "avm", "spinal angio", "myelogra")


def is_head_procedure(text: str | None) -> bool:
    t = (text or "").lower()
    return any(w in t for w in _HEAD_WORDS)


# Physicist corrections that can be applied to a map (all optional). Stored on SkinDoseMap.overrides.
ADJUSTABLE = {
    "weight_kg": "Patient weight (kg): scales the trunk phantom",
    "width_cm": "Patient width, side to side (cm)",
    "thickness_cm": "Patient thickness, front to back (cm)",
    "phantom": "Phantom: trunk | head",
    "orientation": "Patient position: HFS | FFS | HFP | FFP (head/feet first, supine/prone)",
    "offset_lateral_cm": "Isocenter across the patient (cm from the midline, + toward the table's left side)",
    "offset_vertical_cm": "Isocenter height in the patient (cm from the centre, + toward the table top, - toward the ceiling)",
    "offset_longitudinal_cm": "Isocenter along the patient (cm, + toward the head end of the table)",
    "table_transmission": "Table + pad transmission (0-1)",
    "backscatter": "Backscatter factor",
    "table_sign": "Table position direction: 1 or -1 (vendor convention)",
}
ORIENTATIONS = {"HFS": "Head first, supine", "FFS": "Feet first, supine", "HFP": "Head first, prone",
                "FFP": "Feet first, prone"}


def clean_overrides(raw: dict) -> dict:
    """Validate a dict of corrections; drops empty or out-of-range values."""
    out: dict = {}

    def num(k, lo, hi):
        v = raw.get(k)
        if v in (None, ""):
            return
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{ADJUSTABLE[k]}: not a number")
        if not lo <= f <= hi:
            raise ValueError(f"{ADJUSTABLE[k]}: must be between {lo} and {hi}")
        out[k] = f

    num("weight_kg", 2, 300)
    num("width_cm", 8, 70)
    num("thickness_cm", 6, 60)
    num("offset_lateral_cm", -30, 30)
    num("offset_vertical_cm", -30, 30)
    num("offset_longitudinal_cm", -60, 60)
    num("table_transmission", 0.3, 1.0)
    num("backscatter", 1.0, 1.6)
    if raw.get("phantom") in ("trunk", "head"):
        out["phantom"] = raw["phantom"]
    if raw.get("orientation") in ORIENTATIONS:
        out["orientation"] = raw["orientation"]
    if str(raw.get("table_sign", "")) in ("-1", "-1.0"):
        out["table_sign"] = -1.0
    return out


def compute(events: list[IrradiationEvent], weight_kg: float | None = None,
            table_sign: float = 1.0, head: bool = False, adj: dict | None = None,
            kar_correction: float | None = None, kap_correction: float | None = None) -> SkinDoseResult:
    import numpy as np

    adj = adj or {}
    notes: list[str] = []
    c_kar = kar_correction if kar_correction and 0.5 <= kar_correction <= 1.5 else 1.0
    c_kap = kap_correction if kap_correction and 0.5 <= kap_correction <= 1.5 else 1.0
    if c_kar != 1.0 or c_kap != 1.0:
        notes.append(f"Displayed dose corrected with this unit's calibration factors (Ka,r × {c_kar:g}, "
                     f"KAP × {c_kap:g}).")
    else:
        notes.append("No dosimeter calibration factor set for this unit: displayed Ka,r used as is "
                     "(IEC allows ±35 %). Enter the measured factor on the Devices page.")
    if adj:
        notes.append("Corrected by a physicist: " + "; ".join(
            f"{ADJUSTABLE[k].split(':')[0].split(' (')[0]} = {v}" for k, v in adj.items()) + ".")
    weight_kg = adj.get("weight_kg", weight_kg)
    table_sign = adj.get("table_sign", table_sign)
    if "phantom" in adj:
        head = adj["phantom"] == "head"
    bsf = adj.get("backscatter", BSF)
    table_t = adj.get("table_transmission", TABLE_TRANSMISSION)
    scale = 1.0
    if head:
        a, b = HEAD_A_CM, HEAD_B_CM
        if "width_cm" not in adj and "thickness_cm" not in adj:
            notes.append("Head procedure: elliptical head phantom 15.6 × 19.6 cm used.")
    else:
        if weight_kg and 20 <= weight_kg <= 250:
            scale = math.sqrt(weight_kg / REF_WEIGHT_KG)
        elif not ({"width_cm", "thickness_cm"} <= set(adj)):
            notes.append("Patient weight not reported: standard 73 kg adult phantom used.")
        a, b = DEFAULT_A_CM * scale, DEFAULT_B_CM * scale
    if "width_cm" in adj:
        a = adj["width_cm"] / 2
    if "thickness_cm" in adj:
        b = adj["thickness_cm"] / 2
    orient = adj.get("orientation", "HFS")
    # patient frame -> room frame (equipment angles are taken as reported for a head-first supine patient)
    fx = -1.0 if ((orient[0] == "F") != (orient[2] == "P")) else 1.0
    fy = -1.0 if orient[2] == "P" else 1.0
    fz = -1.0 if orient[0] == "F" else 1.0
    if orient != "HFS":
        notes.append(f"Patient position: {ORIENTATIONS[orient].lower()}.")
    off = (adj.get("offset_lateral_cm", 0.0), adj.get("offset_vertical_cm", 0.0),
           adj.get("offset_longitudinal_cm", 0.0))

    usable = [e for e in events if e.rp_dose_gy and e.rp_dose_gy > 0]
    skipped = len(events) - len(usable)
    if skipped:
        notes.append(f"{skipped} event(s) without reference-point air kerma were left out.")

    n_theta = int(round(360 / DTHETA_DEG))
    n_z = int(round(2 * HALF_LENGTH_CM / DZ_CM))
    # theta measured from anterior midline toward the patient's left: x = a sin(t), y = -b cos(t)
    theta = np.radians((np.arange(n_theta) + 0.5) * DTHETA_DEG)
    zc = HALF_LENGTH_CM - (np.arange(n_z) + 0.5) * DZ_CM  # head at the top row
    T, Z = np.meshgrid(theta, zc)
    PX, PY, PZ = a * np.sin(T), -b * np.cos(T), Z
    NX, NY = np.sin(T) / a, -np.cos(T) / b
    nlen = np.hypot(NX, NY)
    NX, NY = NX / nlen, NY / nlen
    # the same skin cells, expressed in room coordinates (grid stays in patient coordinates for display)
    PX, PY, PZ, NX, NY = fx * PX, fy * PY, fz * PZ, fx * NX, fy * NY
    dose = np.zeros_like(PX)

    def first(attr):
        return next((getattr(e, attr) for e in usable if getattr(e, attr) is not None), None)

    t0 = (first("table_longitudinal_mm"), first("table_lateral_mm"), first("table_height_mm"))
    have_table = any(v is not None for v in t0)
    complete = 0
    missing_angle = missing_sid = missing_area = 0

    for e in usable:
        pa, sa = e.primary_angle_deg, e.secondary_angle_deg
        if pa is None:
            missing_angle += 1
        pa = pa or 0.0
        sa = sa or 0.0
        d = _beam_dir(pa, sa)
        sid_iso = (e.source_isocenter_mm / 10) if e.source_isocenter_mm else None
        d_rp = (e.source_rp_mm / 10) if e.source_rp_mm else None
        if sid_iso is None:
            missing_sid += 1
            # keep the IEC relation between reference point and isocenter when only the RP distance is known
            sid_iso = d_rp + RP_OFFSET_CM if d_rp else DEFAULT_SID_ISO_CM
        if d_rp is None:
            d_rp = sid_iso - RP_OFFSET_CM
        if e.dap_gycm2 and e.rp_dose_gy:
            area_rp = (e.dap_gycm2 * c_kap) / (e.rp_dose_gy * c_kar)
        else:
            missing_area += 1
            area_rp = DEFAULT_FIELD_CM2
        area_rp = min(max(area_rp, 4.0), 1600.0)
        if e.primary_angle_deg is not None and e.source_isocenter_mm and e.dap_gycm2:
            complete += 1

        # isocenter follows table motion relative to the first event (table moves, patient moves with it)
        iso = [off[0], off[1], off[2]]
        if have_table:
            dl = (e.table_longitudinal_mm or 0) - (t0[0] or 0) if e.table_longitudinal_mm is not None else 0
            dx = (e.table_lateral_mm or 0) - (t0[1] or 0) if e.table_lateral_mm is not None else 0
            dh = (e.table_height_mm or 0) - (t0[2] or 0) if e.table_height_mm is not None else 0
            iso = [off[0] - table_sign * dx / 10, off[1] + table_sign * dh / 10, off[2] - table_sign * dl / 10]

        sx, sy, sz = iso[0] - d[0] * sid_iso, iso[1] - d[1] * sid_iso, iso[2] - d[2] * sid_iso
        vx, vy, vz = PX - sx, PY - sy, PZ - sz
        t = vx * d[0] + vy * d[1] + vz * d[2]  # depth along the central ray
        # orthonormal field axes: u1 in the transverse plane, u2 completes the frame
        u1 = np.array([-d[1], d[0], 0.0])
        if np.linalg.norm(u1) < 1e-6:
            u1 = np.array([1.0, 0.0, 0.0])
        u1 /= np.linalg.norm(u1)
        u2 = np.cross(np.array(d), u1)
        half = 0.5 * math.sqrt(area_rp) * t / d_rp
        o1 = vx * u1[0] + vy * u1[1] + vz * u1[2]
        o2 = vx * u2[0] + vy * u2[1] + vz * u2[2]
        facing = (vx * NX + vy * NY) < 0  # surface normal points back toward the source
        inside = (t > 0) & (np.abs(o1) <= half) & (np.abs(o2) <= half) & facing
        if not inside.any():
            continue
        dist2 = vx * vx + vy * vy + vz * vz
        k = e.rp_dose_gy * c_kar * (d_rp * d_rp) / dist2 * bsf * F_TISSUE_AIR
        if sy > b:  # source below the table top: beam passes through table and pad
            k = k * table_t
        dose += np.where(inside, k, 0.0)

    if missing_angle:
        notes.append(f"{missing_angle} event(s) had no gantry angles; a straight posterior-anterior beam was assumed.")
    if missing_sid:
        notes.append(f"{missing_sid} event(s) had no source-to-isocenter distance; isocenter assumed 15 cm beyond "
                     f"the reference point ({DEFAULT_SID_ISO_CM:.0f} cm from the source if that is missing too).")
    if missing_area:
        notes.append(f"{missing_area} event(s) had no KAP; a {DEFAULT_FIELD_CM2:.0f} cm² field was assumed.")
    if not have_table:
        notes.append("No table positions reported: all beams placed on the same isocenter, which "
                     "concentrates dose and tends to overestimate the peak.")

    psd = float(dose.max()) if usable else None
    loc = None
    if psd and psd > 0:
        r, c = np.unravel_index(int(dose.argmax()), dose.shape)
        loc = _location_label((c + 0.5) * DTHETA_DEG, float(zc[r]), 0.0)
    grid = np.rint(dose * 1000).astype(int).tolist()
    return SkinDoseResult(
        psd_gy=round(psd, 4) if psd is not None else None,
        grid_mgy=grid,
        z_top_cm=HALF_LENGTH_CM,
        dz_cm=DZ_CM,
        dtheta_deg=DTHETA_DEG,
        a_cm=round(a, 1),
        b_cm=round(b, 1),
        peak_location=loc,
        events_used=len(usable),
        events_skipped=skipped,
        geometry_complete=round(complete / len(usable), 2) if usable else None,
        notes=notes,
        bsf=bsf,
        table_transmission=table_t,
        orientation=orient,
        head=head,
    )


def update_study(session, study: Study, overrides: dict | None = None, user: str | None = None,
                 reason: str | None = None) -> SkinDoseMap | None:
    """(Re)compute the skin dose map for a fluoroscopy study and set study.psd_gy.

    overrides=None keeps whatever corrections are already saved on the map (so a merged follow-up report
    is recomputed with them); overrides={} clears them. The automatic estimate is kept in map.original.
    """
    if study.modality != "XA":
        return None
    from datetime import datetime

    from sqlalchemy import select

    m = session.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == study.id))
    if m is None:
        m = SkinDoseMap(study_id=study.id)
        session.add(m)
    sp = study.standard_protocol
    head = ("HEAD" in (sp.regions or [])) if sp is not None else is_head_procedure(
        " ".join(filter(None, [study.procedure_name, study.study_description])))
    events = list(study.events)
    dev = study.device
    cal = {"kar_correction": getattr(dev, "kar_correction", None), "kap_correction": getattr(dev, "kap_correction", None)}
    auto = compute(events, study.patient_weight_kg, head=head, **cal)
    if study.dose_source == "ocr":
        auto.notes.insert(0, "Approximate map built from the run table on a dose screen: beam angles and air kerma per "
                             "run only; field size, distances and table position use standard values.")
    m.original = {"psd_gy": auto.psd_gy, "peak_location": auto.peak_location, "grid": auto.grid_mgy,
                  "a_cm": auto.a_cm, "b_cm": auto.b_cm, "notes": auto.notes,
                  "phantom": "head" if auto.head else "trunk"}
    if overrides is not None:
        m.overrides = overrides or None
        m.adjusted_by = user if overrides else None
        m.adjusted_at = datetime.now().replace(microsecond=0) if overrides else None
        m.adjust_reason = (reason or None) if overrides else None
    res = compute(events, study.patient_weight_kg, head=head, adj=m.overrides, **cal) if m.overrides else auto
    m.psd_gy = res.psd_gy
    m.grid = res.grid_mgy
    m.z_top_cm, m.dz_cm, m.dtheta_deg = res.z_top_cm, res.dz_cm, res.dtheta_deg
    m.phantom = {"a_cm": res.a_cm, "b_cm": res.b_cm, "bsf": res.bsf, "f": F_TISSUE_AIR,
                 "table": res.table_transmission, "orientation": res.orientation,
                 "type": "head" if res.head else "trunk"}
    m.peak_location = res.peak_location
    m.events_used, m.events_skipped = res.events_used, res.events_skipped
    m.geometry_complete = res.geometry_complete
    m.notes = res.notes
    m.method_version = METHOD_VERSION
    study.psd_gy = res.psd_gy
    return m


def recompute_all(session) -> int:
    from sqlalchemy import select

    n = 0
    for st in session.scalars(select(Study).where(Study.modality == "XA")):
        update_study(session, st)
        n += 1
    return n
