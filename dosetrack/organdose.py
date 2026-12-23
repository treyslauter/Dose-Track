"""CT organ dose and ICRP 103 effective dose from reference-phantom Monte Carlo coefficients.

Data source (published, openly available author manuscript):
  Lee C, Kim KP, Long DJ, Bolch WE. "Organ doses for reference adult male and female undergoing computed
  tomography estimated by Monte Carlo simulations." Med Phys 2011;38(3):1196-1206.
  https://pmc.ncbi.nlm.nih.gov/articles/PMC3055697/
  UF hybrid adult male and female phantoms (built to ICRP Publication 89 reference anatomy, the basis of the
  NCI's NCICT), Siemens Sensation 16, 120 kVp, organ dose per 100 mAs for head (0-18 cm from the vertex),
  chest (27-54 cm male / 27-50 cm female) and abdomen-pelvis (54-87 cm / 54-82 cm) scan ranges; Table 1
  gives the simulated CTDI100 in the 16 and 32 cm phantoms used here to normalise to CTDIvol.

Method:
  1. h_organ = (organ dose per 100 mAs) / (CTDIw per 100 mAs) / f(D_ref): organ dose per unit SSDE for the
     reference phantom, where f is the AAPM SSDE conversion factor and D_ref the reference phantom diameter.
  2. Patient organ dose = h_organ x SSDE of each series, summed over series. Scaling by SSDE carries the
     patient's size (AAPM Report 246: organ dose for organs inside the scan range tracks SSDE). This is how
     children are handled, with a wider uncertainty because the coefficients come from adult anatomy.
  3. Effective dose E = sum of w_T x H_T with ICRP Publication 103 tissue weighting factors, using organ doses
     averaged over the male and female phantoms (as ICRP 103 defines E), remainder = mean of 13 tissues.

Limits, stated wherever the numbers are shown:
  * Coefficients exist for head, chest and abdomen-pelvis ranges. Chest-abdomen-pelvis sums chest and
    abdomen-pelvis; abdomen-only or pelvis-only scans use abdomen-pelvis (organs at the far end are
    overestimated). Neck, spine-only, extremity and cardiac-only scans are not estimated.
  * 120 kVp and one scanner model; tube current modulation, other kVp and scan-length differences add error.
  * Tissues not tabulated by the source use surrogates (bone surface <- active marrow, lymph nodes <- muscle,
    extrathoracic airways <- mean of oral cavity and trachea).
  Typical uncertainty is +/-30 % for adults with a measured size and a standard scan range, larger otherwise.

Other providers (e.g. NCICT, licensed separately from the NCI) plug in through OrganDoseProvider.
"""

from __future__ import annotations

import math
import logging
from dataclasses import dataclass, field
from typing import Protocol

from .dosimetry import classify_region, is_head_region
from .ssde import conversion_factor

SOURCE = ("Lee C, Kim KP, Long DJ, Bolch WE. Med Phys 2011;38:1196-1206 (UF/ICRP-89 reference adult phantoms, "
          "120 kVp); ICRP Publication 103 tissue weighting factors; SSDE size scaling per AAPM Reports 204/220/246/293")
SOURCE_URL = "https://pmc.ncbi.nlm.nih.gov/articles/PMC3055697/"
log = logging.getLogger(__name__)
METHOD = "icrp-ref-v1"
METHOD_Z = "icrp-ref-z-v1"  # v0.8: patient scan range, height and centring

# CTDIw per 100 mAs at 120 kVp from the source's simulated CTDI100 (Table 1): centre and mean of 12, 3, 6 o'clock
CTDIW_HEAD = 13.1 / 3 + 2 / 3 * (15.6 + 14.9 + 13.6) / 3  # 16 cm phantom
CTDIW_BODY = 3.2 / 3 + 2 / 3 * (6.7 + 6.7 + 5.9) / 3  # 32 cm phantom

# Reference phantom effective diameters (cm) assumed for normalising to SSDE (ICRP 89 reference adults).
D_REF = {"head": 17.0, "M": 27.0, "F": 25.0}

REGIONS = ("head", "chest", "abdpel")

# Organ dose, mGy per 100 mAs, 120 kVp: (head, chest, abdomen-pelvis). None = not reported (negligible).
# Female ovary/uterus rows: the PMC rendering of Table 3 labels the two gonad/uterus rows with the male names;
# they are the female pelvic organs (uterus, ovaries) and are used as such here.
_M = {
    "brain": (10.0, 0.1, None), "pituitary": (9.2, None, None), "eye_lens": (13.6, None, None),
    "eyes": (12.6, None, None), "salivary_glands": (5.1, 0.6, None), "oral_cavity": (6.3, 0.5, None),
    "spinal_cord": (0.3, 2.3, 2.5), "thyroid": (0.3, 6.2, None), "oesophagus": (None, 5.4, 0.7),
    "trachea": (0.2, 6.4, None), "thymus": (None, 6.8, None), "lung": (None, 6.8, 0.4),
    "breast": (None, 6.7, 0.1), "heart": (None, 7.1, 0.7), "stomach": (None, 3.0, 4.6),
    "liver": (None, 3.7, 4.0), "gallbladder": (None, 1.0, 5.3), "adrenals": (None, 1.4, 4.9),
    "spleen": (None, 3.4, 4.6), "pancreas": (None, 0.6, 5.6), "kidneys": (None, 0.6, 6.8),
    "small_intestine": (None, 0.2, 6.2), "colon": (None, 0.2, 7.3), "rectosigmoid": (None, None, 4.7),
    "bladder": (None, None, 5.3), "prostate": (None, None, 2.2), "testes": (None, None, 0.7),
    "skin": (0.9, 1.5, 1.8), "muscle": (0.2, 1.7, 2.6), "red_marrow": (0.6, 1.9, 2.2),
}
_F = {
    "brain": (10.7, 0.1, None), "pituitary": (9.6, 0.1, None), "eye_lens": (13.3, None, None),
    "eyes": (13.0, 0.1, None), "salivary_glands": (4.9, 0.7, None), "oral_cavity": (8.0, 0.4, None),
    "spinal_cord": (0.5, 2.8, 3.2), "thyroid": (0.5, 5.9, None), "oesophagus": (0.1, 5.8, 0.8),
    "trachea": (0.2, 6.8, 0.1), "thymus": (0.2, 7.4, 0.1), "lung": (None, 7.3, 0.6),
    "breast": (None, 5.9, 0.5), "heart": (None, 7.1, 0.8), "stomach": (None, 2.6, 6.1),
    "liver": (None, 3.6, 5.2), "gallbladder": (None, 1.4, 6.2), "adrenals": (None, 1.2, 6.2),
    "spleen": (None, 2.6, 6.7), "pancreas": (None, 0.9, 6.8), "kidneys": (None, 0.6, 9.0),
    "small_intestine": (None, 0.2, 7.3), "colon": (None, 0.2, 8.2), "rectosigmoid": (None, None, 4.9),
    "bladder": (None, None, 4.9), "uterus": (None, None, 4.2), "ovaries": (None, None, 5.6),
    "skin": (1.0, 1.4, 2.0), "muscle": (0.3, 1.6, 2.8), "red_marrow": (1.8, 1.7, 2.0),
}

ORGAN_LABELS = {
    "brain": "Brain", "pituitary": "Pituitary", "eye_lens": "Eye lens", "eyes": "Eyes", "salivary_glands":
    "Salivary glands", "oral_cavity": "Oral mucosa", "spinal_cord": "Spinal cord", "thyroid": "Thyroid",
    "oesophagus": "Oesophagus", "trachea": "Trachea", "thymus": "Thymus", "lung": "Lungs", "breast": "Breast",
    "heart": "Heart", "stomach": "Stomach", "liver": "Liver", "gallbladder": "Gall bladder",
    "adrenals": "Adrenals", "spleen": "Spleen", "pancreas": "Pancreas", "kidneys": "Kidneys",
    "small_intestine": "Small intestine", "colon": "Colon", "rectosigmoid": "Rectosigmoid",
    "bladder": "Urinary bladder", "prostate": "Prostate", "testes": "Testes", "uterus": "Uterus",
    "ovaries": "Ovaries", "skin": "Skin", "muscle": "Muscle", "red_marrow": "Red (active) marrow",
}

# ICRP 103 tissue weighting factors
W_T = {"red_marrow": 0.12, "colon": 0.12, "lung": 0.12, "stomach": 0.12, "breast": 0.12, "remainder": 0.12,
       "gonads": 0.08, "bladder": 0.04, "oesophagus": 0.04, "liver": 0.04, "thyroid": 0.04,
       "bone_surface": 0.01, "brain": 0.01, "salivary_glands": 0.01, "skin": 0.01}
REMAINDER_M = ["adrenals", "extrathoracic", "gallbladder", "heart", "kidneys", "lymph_nodes", "muscle",
               "oral_cavity", "pancreas", "prostate", "small_intestine", "spleen", "thymus"]
REMAINDER_F = [t if t != "prostate" else "uterus" for t in REMAINDER_M]


def _h(table: dict, region_idx: int, region: str, sex: str) -> dict[str, float]:
    """Organ dose per unit SSDE for one scan region of one reference phantom."""
    ctdiw = CTDIW_HEAD if region == "head" else CTDIW_BODY
    d_ref = D_REF["head"] if region == "head" else D_REF[sex]
    f_ref = conversion_factor(d_ref, "head" if region == "head" else "body", region == "head")
    out = {}
    for organ, vals in table.items():
        v = vals[region_idx]
        if v is not None:
            out[organ] = v / ctdiw / f_ref
    return out


H = {sex: {region: _h(tbl, i, region, sex) for i, region in enumerate(REGIONS)}
     for sex, tbl in (("M", _M), ("F", _F))}


# ----------------------------------------------------------------------------- scan-range (z) model, v0.8
#
# Lee et al. give organ doses for three fixed scan ranges. To use the patient's actual scan range, each organ is
# given an extent along the body (cm below the vertex of the reference phantom) and a full-coverage coefficient
# h_full (organ dose per unit SSDE when the whole organ is in the beam). Both are FITTED to Lee's own table:
# for each organ, the extent and h_full that best reproduce its three published values (head, chest,
# abdomen-pelvis) when the dose along z is 1 inside a range and falls off as exp(-d / LAMBDA) outside it
# (scatter). The model therefore reproduces Lee et al. at their reference ranges and interpolates between them.
# Tissues spread through the body (red marrow, skin, muscle, spinal cord) use a dose density per cm instead.
# Patient height scales all positions (height / ICRP 89 reference height). This is an approximation of a
# voxel-phantom calculation; uncertainty is stated with each result.

LAMBDA_CM = 4.0  # assumed scatter fall-off length along z outside the scanned range
LEE_RANGES = {"M": {"head": (0.0, 18.0), "chest": (27.0, 54.0), "abdpel": (54.0, 87.0)},
              "F": {"head": (0.0, 18.0), "chest": (27.0, 50.0), "abdpel": (54.0, 82.0)}}
DISTRIBUTED = ("red_marrow", "skin", "muscle", "spinal_cord")
_LEG_DENSITY = {"red_marrow": 0.15, "skin": 0.8, "muscle": 0.8, "spinal_cord": 0.0}  # x abdomen-pelvis density


def region_range_cm(region: str, sex: str | None, hs: float = 1.0) -> tuple[float, float]:
    """Reference scan range of a region in cm below the vertex, scaled to the patient's height."""
    sx = sex if sex in ("M", "F") else "M"
    r = LEE_RANGES[sx]
    if region == "cap":
        a, b = r["chest"][0], r["abdpel"][1]
    else:
        a, b = r.get(region, r["chest"])
    return a * hs, b * hs


def _coverage(a, b, s: float, e: float, lam: float = LAMBDA_CM):
    """Mean relative dose over organ extent [a, b] for a scan of [s, e] (numpy-friendly)."""
    import numpy as np

    a, b = np.asarray(a, float), np.asarray(b, float)
    inside = np.clip(np.minimum(b, e) - np.maximum(a, s), 0, None)
    lo_end = np.minimum(b, s)
    below = np.where(a < s, lam * (np.exp(-(s - lo_end) / lam) - np.exp(-(s - a) / lam)), 0.0)
    hi_start = np.maximum(a, e)
    above = np.where(b > e, lam * (np.exp(-(hi_start - e) / lam) - np.exp(-(b - e) / lam)), 0.0)
    return (inside + below + above) / np.maximum(b - a, 1e-6)


# Approximate organ extents (cm below the vertex) in the coordinates of Lee et al.'s scan ranges, from ICRP
# Publication 89 reference anatomy. They are the starting point of the fit, which may move each end by up to
# 10 cm (at a cost) to match Lee's three values; the fit alone cannot place an organ, three numbers being too few.
PRIOR_EXTENT = {
    "M": {"brain": (1, 16), "pituitary": (9, 10), "eye_lens": (8, 9), "eyes": (7, 10), "salivary_glands": (11, 19),
          "oral_cavity": (13, 18), "thyroid": (26, 30), "oesophagus": (27, 50), "trachea": (24, 34),
          "thymus": (30, 37), "lung": (29, 52), "breast": (36, 46), "heart": (38, 50), "stomach": (48, 60),
          "liver": (45, 62), "gallbladder": (54, 58), "adrenals": (50, 56), "spleen": (47, 57),
          "pancreas": (52, 58), "kidneys": (54, 66), "small_intestine": (58, 80), "colon": (56, 85),
          "rectosigmoid": (74, 86), "bladder": (80, 88), "prostate": (85, 89), "testes": (90, 95)},
    "F": {"brain": (1, 15), "pituitary": (9, 10), "eye_lens": (8, 9), "eyes": (7, 10), "salivary_glands": (11, 18),
          "oral_cavity": (13, 17), "thyroid": (25, 29), "oesophagus": (26, 47), "trachea": (23, 32),
          "thymus": (29, 35), "lung": (28, 48), "breast": (34, 46), "heart": (36, 47), "stomach": (45, 56),
          "liver": (43, 58), "gallbladder": (51, 55), "adrenals": (47, 52), "spleen": (44, 54),
          "pancreas": (49, 55), "kidneys": (51, 62), "small_intestine": (55, 75), "colon": (53, 80),
          "rectosigmoid": (70, 80), "bladder": (76, 83), "uterus": (72, 80), "ovaries": (72, 78)},
}
PRIOR_WEIGHT = 0.002  # cost per cm^2 of moving an organ end, against relative squared error of the fit


def _fit_organ(vals: tuple, sex: str, organ: str) -> tuple[float, float, float]:
    import numpy as np

    a0, b0 = PRIOR_EXTENT[sex].get(organ, (0, 100))
    ga = np.arange(max(0.0, a0 - 10), a0 + 10.5, 0.5)
    gb = np.arange(max(0.0, b0 - 10), b0 + 10.5, 0.5)
    A, B = np.meshgrid(ga, gb, indexing="ij")
    ok = B - A >= 1.0
    A, B = A[ok], B[ok]
    L = np.array([v if v is not None else 0.0 for v in vals])
    w = np.array([1.0 if v is not None else 0.3 for v in vals])
    C = np.stack([_coverage(A, B, *LEE_RANGES[sex][r]) for r in REGIONS])  # 3 x N
    h = (w[:, None] * C * L[:, None]).sum(0) / np.maximum((w[:, None] * C * C).sum(0), 1e-12)
    err = (w[:, None] * (h * C - L[:, None]) ** 2).sum(0) / max(float((w * L * L).sum()), 1e-12)
    i = int(np.argmin(err + PRIOR_WEIGHT * ((A - a0) ** 2 + (B - b0) ** 2)))
    return float(A[i]), float(B[i]), float(h[i])


def _density(vals: tuple, sex: str, organ: str) -> list[tuple[float, float, float]]:
    """Piecewise dose density per cm (organ dose per SSDE per cm of scan) for a distributed tissue."""
    r = LEE_RANGES[sex]
    d = {k: (vals[i] or 0.0) / (r[k][1] - r[k][0]) for i, k in enumerate(REGIONS)}
    segs = [(r["head"][0], r["head"][1], d["head"]), (r["head"][1], r["chest"][0], (d["head"] + d["chest"]) / 2),
            (r["chest"][0], r["chest"][1], d["chest"])]
    if r["chest"][1] < r["abdpel"][0]:
        segs.append((r["chest"][1], r["abdpel"][0], (d["chest"] + d["abdpel"]) / 2))
    segs += [(r["abdpel"][0], r["abdpel"][1], d["abdpel"]),
             (r["abdpel"][1], H_LEGS_END[sex], d["abdpel"] * _LEG_DENSITY.get(organ, 0.5))]
    return segs


H_LEGS_END = {"M": 176.0, "F": 163.0}


def _build_z_model():
    model = {}
    for sex, tbl in (("M", _M), ("F", _F)):
        out = {}
        for organ, vals in tbl.items():
            region_h = [H[sex][r].get(organ) for r in REGIONS]  # per SSDE
            per_ssde = tuple(v if v is not None else None for v in region_h)
            if organ in DISTRIBUTED:
                out[organ] = ("dist", _density(per_ssde, sex, organ))
            else:
                out[organ] = ("organ", _fit_organ(per_ssde, sex, organ))
        model[sex] = out
    return model


_Z_MODEL = None


def z_model():
    global _Z_MODEL
    if _Z_MODEL is None:
        _Z_MODEL = _build_z_model()
    return _Z_MODEL


def z_organ_doses(start_cm: float, end_cm: float, ssde: float, sex: str, hs: float = 1.0) -> dict[str, float]:
    """Organ doses (mGy) for one series scanned from start_cm to end_cm below the patient's vertex."""
    s, e = sorted((start_cm / hs, end_cm / hs))  # into reference-phantom coordinates
    out = {}
    for organ, (kind, p) in z_model()[sex].items():
        if kind == "organ":
            a, b, h = p
            v = h * float(_coverage(a, b, s, e))
        else:
            v = sum(dens * max(0.0, min(hi, e) - max(lo, s)) for lo, hi, dens in p)
        if v > 0:
            out[organ] = v * ssde
    return out


def organ_extents(sex: str, hs: float = 1.0) -> dict[str, tuple[float, float]]:
    """Fitted organ extents (cm below vertex, scaled to the patient) for display."""
    return {o: (p[0] * hs, p[1] * hs) for o, (kind, p) in z_model()[sex].items() if kind == "organ"}


@dataclass
class OrganDoseResult:
    organs_mgy: dict[str, float]  # for the patient's sex (sex-averaged when sex unknown)
    effective_dose_msv: float | None  # ICRP 103, sex-averaged
    uncertainty_pct: int
    regions: list[str]
    notes: list[str] = field(default_factory=list)
    method: str = METHOD
    source: str = SOURCE

    def as_dict(self) -> dict:
        return {"organs_mgy": {k: round(v, 2) for k, v in self.organs_mgy.items()},
                "effective_dose_msv": None if self.effective_dose_msv is None else round(self.effective_dose_msv, 2),
                "uncertainty_pct": self.uncertainty_pct, "regions": self.regions, "notes": self.notes,
                "method": self.method, "source": self.source}


class OrganDoseProvider(Protocol):
    name: str

    def estimate(self, study) -> OrganDoseResult | None: ...


def _event_regions(ev, study_text: str) -> tuple[list[str], bool]:
    """Which coefficient ranges a CT series covers, and whether that mapping is approximate."""
    text = " ".join(filter(None, [ev.target_region, ev.protocol]))
    region = classify_region(ev.target_region, ev.protocol) or classify_region(study_text)
    blob = f"{text} {study_text}".lower()
    if region == "head":
        return ["head"], False
    if region == "head_neck":
        return ["head"], True  # neck organs (thyroid) beyond the head range are underestimated
    if region == "trunk":
        return ["chest", "abdpel"], False
    if region == "chest":
        if any(k in blob for k in ("cardiac", "coronar", "heart", "calcium")):
            return [], True
        return ["chest"], False
    if region == "abdomen":
        both = ("abd" in blob or "abdomen" in blob) and "pelv" in blob
        return ["abdpel"], not both
    return [], True


event_regions = _event_regions


def _is_localizer(ev) -> bool:
    """Localizers and bolus-tracking / monitoring scans: they irradiate a few slices, not the scan range."""
    if getattr(ev, "is_monitoring", False):
        return True
    t = (ev.ct_acquisition_type or "").lower()
    return "constant angle" in t or "localizer" in t or "scout" in t or (ev.ctdivol_mgy or 0) < 0.5


def _effective(organs_m: dict, organs_f: dict) -> float:
    def tissue(org: dict, t: str) -> float:
        if t == "bone_surface":
            return org.get("red_marrow", 0.0)
        if t == "lymph_nodes":
            return org.get("muscle", 0.0)
        if t == "extrathoracic":
            return (org.get("oral_cavity", 0.0) + org.get("trachea", 0.0)) / 2
        return org.get(t, 0.0)

    def h_t(t: str, org: dict, sex: str) -> float:
        if t == "gonads":
            return org.get("testes", 0.0) if sex == "M" else org.get("ovaries", 0.0)
        if t == "remainder":
            names = REMAINDER_M if sex == "M" else REMAINDER_F
            return sum(tissue(org, n) for n in names) / len(names)
        return tissue(org, t)

    return sum(w * (h_t(t, organs_m, "M") + h_t(t, organs_f, "F")) / 2 for t, w in W_T.items())


class ICRPReferenceProvider:
    """Reference-phantom coefficients scaled by each series' SSDE (default, no licence needed)."""

    name = "icrp-ref"

    def estimate(self, study) -> OrganDoseResult | None:
        if study.modality != "CT":
            return None
        notes: list[str] = []
        sp = study.standard_protocol
        study_text = " ".join(filter(None, [sp.name if sp else None, study.study_description]))
        age = study.patient_age_years
        sex = (study.patient.sex or "").upper()[:1] if study.patient else ""
        tot = {"M": {}, "F": {}}
        regions_used: set[str] = set()
        approximate = unsized = False
        skipped = 0
        from .anatomy import PERIPHERAL_ORGANS, height_scale, miscentering_factor

        h_m = getattr(study, "patient_height_m", None)
        hs = height_scale(h_m * 100 if h_m else None, sex)
        anat = getattr(study, "anatomy", None) or {}
        conf = anat.get("confidence")
        measured = set(anat.get("measured_events") or [])
        manual = bool(anat.get("manual"))
        z_used = 0
        for ev in study.events:
            if _is_localizer(ev):
                continue
            regs, approx = _event_regions(ev, study_text)
            rs, re_ = getattr(ev, "range_start_cm", None), getattr(ev, "range_end_cm", None)
            # the scan-range model is used when the range was measured (scan positions + a landmark) or set by a
            # physicist; reference ranges alone reproduce the region method, which is used then
            use_z = rs is not None and re_ is not None and re_ - rs > 0.5 and (manual or ev.id in measured)
            if not regs and not use_z:
                skipped += 1
                continue
            head = regs == ["head"] if regs else is_head_region(ev.target_region, ev.protocol, ev.phantom)
            ssde_val = ev.ssde_mgy
            if ssde_val is None and ev.ctdivol_mgy is not None:
                if age is not None and age < 18:
                    skipped += 1
                    unsized = True
                    continue
                # adult without a measured size: assume the reference adult
                d = D_REF["head"] if head else D_REF[sex if sex in ("M", "F") else "M"]
                ssde_val = ev.ctdivol_mgy * conversion_factor(d, ev.phantom or ("head" if head else "body"), head)
                unsized = True
            if ssde_val is None:
                continue
            if use_z:
                z_used += 1
                regions_used.update(regs or ["scan range"])
                for sx in ("M", "F"):
                    for organ, v in z_organ_doses(ev.range_start_cm, ev.range_end_cm, ssde_val, sx, hs).items():
                        tot[sx][organ] = tot[sx].get(organ, 0.0) + v
                continue
            approximate |= approx
            for r in regs:
                regions_used.add(r)
                for s in ("M", "F"):
                    for organ, h in H[s][r].items():
                        tot[s][organ] = tot[s].get(organ, 0.0) + h * ssde_val
        if not regions_used:
            return None
        mis = (getattr(study, "centering", None) or {}).get("radial_cm")
        fmis = miscentering_factor(mis)
        if fmis > 1.0:
            for sx in ("M", "F"):
                for organ in PERIPHERAL_ORGANS & set(tot[sx]):
                    tot[sx][organ] *= fmis
        if sex in ("M", "F"):
            organs = dict(tot[sex])
        else:
            keys = set(tot["M"]) | set(tot["F"])
            organs = {k: (tot["M"].get(k, 0.0) + tot["F"].get(k, 0.0)) / 2 for k in keys}
            notes.append("Patient sex not reported: organ doses averaged over the male and female phantoms.")
        organs = {k: v for k, v in organs.items() if v >= 0.05}
        e = _effective(tot["M"], tot["F"])
        unc = 30
        if approximate:
            unc += 15
            notes.append("Scan range only approximately matches the reference ranges (e.g. abdomen-only or "
                         "pelvis-only scanned as abdomen-pelvis).")
        if unsized:
            unc += 20
            notes.append("No patient size for some series: reference adult size assumed (children without a "
                         "size are left out).")
        if age is not None and age < 18:
            unc += 20
            notes.append("Child: adult coefficients scaled by patient size (SSDE). Organ positions differ in "
                         "children, so treat as indicative.")
        if skipped:
            notes.append(f"{skipped} series not estimated (scan range not covered by the coefficients).")
        if z_used:
            if conf == "medium":
                unc += 10
            elif conf != "high":
                unc += 15
            notes.append(f"Organ doses use each series' scan range on the patient ({z_used} series; mapping: "
                         f"{anat.get('method') or 'reference ranges'}"
                         f"{', adjusted by a physicist' if manual else ''}). Organ "
                         f"positions are fitted to Lee et al. 2011 and scaled to patient height (× {hs:.2f}).")
        if fmis > 1.0:
            notes.append(f"Patient {mis:.1f} cm off isocentre: peripheral organs (skin, breast, thyroid, eye lens, "
                         f"salivary glands, testes) × {fmis:.2f} for bowtie-filter mismatch (Li 2007, Toth 2007).")
        notes.append("120 kVp reference coefficients; other kVp and tube current modulation add error.")
        order = {r: i for i, r in enumerate(REGIONS + ("scan range",))}
        return OrganDoseResult(organs_mgy=organs, effective_dose_msv=e, uncertainty_pct=min(unc, 90),
                               regions=sorted(regions_used, key=lambda r: order.get(r, 9)), notes=notes,
                               method=METHOD_Z if z_used else METHOD)


class NCICTProvider:
    """Hook for NCICT (NCI, licensed separately). Not bundled: DoseTrack would export the study's series
    (scan range, CTDIvol, kVp, phantom age/sex) to NCICT's batch input and read its organ dose output back.
    Set DOSETRACK_ORGAN_DOSE_PROVIDER=ncict once a licensed copy is installed and this adapter is completed."""

    name = "ncict"

    def estimate(self, study) -> OrganDoseResult | None:  # pragma: no cover - needs a licensed install
        raise NotImplementedError("NCICT is not installed. Request a licence from the NCI, then connect it here.")


PROVIDERS: dict[str, OrganDoseProvider] = {"icrp-ref": ICRPReferenceProvider(), "ncict": NCICTProvider()}


def default_method(session=None) -> str:
    """The organ dose method a physicist chose on the settings page (default: ICRP reference phantoms)."""
    from .organdose_size import DEFAULT_METHOD, METHODS

    if session is None:
        return DEFAULT_METHOD
    try:
        from .models import AppSetting

        row = session.get(AppSetting, "organ_dose_method")
    except Exception:
        return DEFAULT_METHOD
    return row.value if row is not None and row.value in METHODS else DEFAULT_METHOD


def _slim(d: dict) -> dict:
    keep = ("method", "label", "available", "reason", "organs_mgy", "organ_unc_pct", "fallback_organs",
            "covered_organs", "effective_dose_msv", "effective_source", "uncertainty_pct", "notes", "regions",
            "population")
    out = {k: d.get(k) for k in keep if k in d}
    out["organs_mgy"] = {k: round(v, 3) for k, v in (d.get("organs_mgy") or {}).items()}
    if out.get("effective_dose_msv") is not None:
        out["effective_dose_msv"] = round(out["effective_dose_msv"], 3)
    return out


def update_study(study) -> OrganDoseResult | None:
    from sqlalchemy.orm import object_session

    from .config import get_settings
    from .organdose_size import METHODS, estimate_duke, estimate_turner

    if getattr(study, "modality", None) == "CT":
        from .anatomy import map_ranges

        map_ranges(study)
    provider = PROVIDERS.get(get_settings().organ_dose_provider) or PROVIDERS["icrp-ref"]
    try:
        res = provider.estimate(study)
    except NotImplementedError:
        res = PROVIDERS["icrp-ref"].estimate(study)
    base = res.as_dict() if res else None
    if base is None:
        study.organ_doses = None
        study.effective_dose_icrp103_msv = None
        return None
    methods = {"icrp-ref": _slim(dict(base, method="icrp-ref", label=METHODS["icrp-ref"]["label"], available=True,
                                      effective_source="ICRP 103 weights on the reference-phantom organs",
                                      covered_organs=list(base["organs_mgy"])))}
    try:
        sess = object_session(study)
    except Exception:  # SimpleNamespace studies from the simulator
        sess = None
    if getattr(study, "events", None) is not None and sess is not None:
        for fn in (estimate_turner, estimate_duke):
            try:
                r = fn(study, base)
            except Exception as e:  # an alternative method must never block the default estimate
                log.exception("Organ dose method failed")
                r = {"method": fn.__name__, "available": False, "reason": f"{type(e).__name__}: {e}"}
            methods[r["method"]] = _slim(r)
    requested = getattr(study, "organ_dose_method", None) or default_method(sess)
    chosen = requested if methods.get(requested, {}).get("available") else "icrp-ref"
    sel = methods[chosen]
    out = dict(base)
    if chosen != "icrp-ref":
        out.update(organs_mgy=sel["organs_mgy"], effective_dose_msv=sel.get("effective_dose_msv"),
                   uncertainty_pct=sel.get("uncertainty_pct") or base["uncertainty_pct"], notes=sel.get("notes", []),
                   regions=sel.get("regions", base["regions"]), method=chosen, source=METHODS[chosen]["source"],
                   organ_unc_pct=sel.get("organ_unc_pct"), fallback_organs=sel.get("fallback_organs", []))
    out["selected_method"] = chosen
    if requested != chosen:
        out["fallback_reason"] = (f"{METHODS.get(requested, {}).get('short', requested)} not available for this "
                                  f"study: {methods.get(requested, {}).get('reason') or 'not computed'}. "
                                  f"ICRP reference method shown.")
    out["requested_method"] = requested
    out["methods"] = methods
    study.organ_doses = out
    e = out.get("effective_dose_msv")
    study.effective_dose_icrp103_msv = round(e, 3) if e else None
    return res


def sorted_organs(organs: dict) -> list[tuple[str, str, float]]:
    from .organdose_size import EXTRA_LABELS

    labels = {**ORGAN_LABELS, **EXTRA_LABELS}
    return sorted(((k, labels.get(k, k), v) for k, v in organs.items()), key=lambda r: -r[2])


__all__ = ["update_study", "PROVIDERS", "ORGAN_LABELS", "W_T", "H", "sorted_organs", "math"]
