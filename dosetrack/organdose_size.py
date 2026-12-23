"""Size-specific CT organ dose methods from published CTDIvol-normalised coefficients (v0.10).

Two methods, next to the default ICRP reference-phantom method (organdose.py, Lee et al. 2011):

turner2011  Turner AC, Zhang D, Khatonabadi M, et al. The feasibility of patient size-corrected,
            scanner-independent organ dose estimates for abdominal CT exams. Med Phys 2011;38:820-829.
            PMC3037972, Table 2. Organ dose / CTDIvol(32 cm) = A * exp(B * perimeter[cm]).
            Scope: abdominal exams, organs fully inside the scan (liver, stomach, adrenals, kidneys,
            pancreas, spleen, gallbladder), fixed tube current, 4 scanners averaged; perimeters 36-125 cm.

duke        Samei group, XCAT patient models, fixed tube current, h = exp(alpha * d + beta):
            adults  Sahbaee P, Segars WP, Samei E. Patient-based estimation of organ dose for a population of
                    58 adult patients across 13 protocol categories. Med Phys 2014;41:072104. PMC4105960,
                    Table II (organ h vs average body diameter in the scan, CTDIvol 32 cm; chest, liver,
                    liver-to-kidney, abdomen) and Table III (effective dose k vs diameter, 10 body protocols).
                    The organ fits for abdomen-pelvis, chest-abdomen-pelvis, pelvis, adrenals, kidneys and
                    kidneys-to-bladder are only in the paper's supplementary material, which is not openly
                    available, so those exams are not estimated with this method (effective dose still is).
            children Tian X, Li X, Segars WP, Paulson EK, Frush DP, Samei E. Pediatric chest and abdominopelvic CT:
                    organ dose estimation based on 42 patient models. Radiology 2014;270:535-547. PMC4228746,
                    Tables 4 and 5 (scanner-averaged alpha_O, beta_O; CTDIvol 16 cm; diameters 10-25 cm).

Uncertainty, per AAPM Report 246 (2019): organ dose methods can differ by up to 50 %; tube current modulation
simplification about 20 %; organ start/end position 10-33 % for organs at the edge of the scan. Each organ's
stated uncertainty here combines the published fit residual, the rounding of the published coefficients
(adult Duke alphas are printed to 0.01) and 20 % for tube current modulation, in quadrature.
"""

from __future__ import annotations

import math
import re

from .dosimetry import classify_region

# ------------------------------------------------------------------------------------------- method catalogue

METHODS = {
    "icrp-ref": {
        "label": "ICRP reference phantoms (Lee 2011)",
        "short": "Lee 2011",
        "source": "Lee C, Kim KP, Long DJ, Bolch WE. Organ doses for reference adult male and female undergoing "
                  "computed tomography estimated by Monte Carlo simulations. Med Phys 2011;38:1196-1206.",
        "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC3055697/",
        "scope": "Head, chest and abdomen-pelvis, any series; organ positions from the patient's scan range when the "
                 "localizer is available (v0.8); size through SSDE; every ICRP 103 organ, so effective dose is "
                 "complete.",
        "uncertainty": "About ±30 % for organs in the scan, more for children, unknown size or approximate ranges.",
        "covers": "All CT exams with a head, chest or abdomen-pelvis range",
    },
    "turner2011": {
        "label": "Size-corrected abdominal coefficients (Turner 2011)",
        "short": "Turner 2011",
        "source": "Turner AC, Zhang D, Khatonabadi M, et al. The feasibility of patient size-corrected, "
                  "scanner-independent organ dose estimates for abdominal CT exams. Med Phys 2011;38:820-829 "
                  "(Table 2).",
        "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC3037972/",
        "scope": "Abdominal exams only (abdomen, abdomen-pelvis, chest-abdomen-pelvis), 7 organs fully in the scan: "
                 "liver, stomach, adrenals, kidneys, pancreas, spleen, gall bladder. Size = patient perimeter. "
                 "Other organs and effective dose come from the ICRP reference method and are marked.",
        "uncertainty": "About ±25 % for the 7 organs (fits R² 0.95-0.99 across four 64-slice scanners; fixed tube "
                       "current only, so about 20 % extra with modulation).",
        "covers": "Abdominal CT, 7 organs",
    },
    "duke": {
        "label": "XCAT patient models, size-specific (Duke: Sahbaee 2014, Tian 2014)",
        "short": "Duke XCAT",
        "source": "Adults: Sahbaee P, Segars WP, Samei E. Med Phys 2014;41:072104 (Tables II, III). Children: "
                  "Tian X, Li X, Segars WP, Paulson EK, Frush DP, Samei E. Radiology 2014;270:535-547 (Tables 4, 5).",
        "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC4105960/",
        "url2": "https://pmc.ncbi.nlm.nih.gov/articles/PMC4228746/",
        "scope": "Adults: chest, liver, liver-to-kidney and abdomen exams (organ doses); effective dose for 10 body "
                 "protocols including abdomen-pelvis and chest-abdomen-pelvis. Children (0-17): chest and "
                 "abdomen-pelvis. Size = average body diameter in the scan. Adult abdomen-pelvis, CAP and pelvis "
                 "organ fits are only in the paper's non-public supplement: those fall back to the ICRP method.",
        "uncertainty": "In-scan organs about ±30-35 % (fit residual, coefficient rounding, 20 % for tube current "
                       "modulation); organs outside the scan often ±50 % or more.",
        "covers": "Adult chest/abdomen, paediatric chest/abdomen-pelvis",
    },
}
DEFAULT_METHOD = "icrp-ref"
TCM_PCT = 20.0

# --------------------------------------------------------------------------------------------- coefficients

# Turner 2011 Table 2: organ -> (A, B, R2); perimeter range of the models 36.3-124.5 cm
TURNER = {"liver": (3.824, -0.0120, 0.98), "stomach": (3.780, -0.0113, 0.97), "adrenals": (4.029, -0.0128, 0.95),
          "kidneys": (3.969, -0.0124, 0.99), "pancreas": (3.715, -0.0122, 0.97), "spleen": (3.514, -0.0111, 0.95),
          "gallbladder": (3.994, -0.0115, 0.95)}
TURNER_P = (36.3, 124.5)

# Sahbaee 2014 Table II: protocol -> organ -> (alpha, beta, RMSE, mean h, sd h). CTDIvol in the 32 cm phantom.
_SAHBAEE_ORGANS = ["red_marrow", "bone_surface", "skin", "brain", "eyes", "larynx_pharynx", "thyroid", "trachea",
                   "oesophagus", "lung", "thymus", "breast", "heart", "liver", "stomach", "spleen", "colon",
                   "adrenals", "pancreas", "small_intestine", "kidneys", "gallbladder", "ovaries", "uterus", "vagina",
                   "bladder", "prostate", "testes"]
_SAHBAEE_RAW = {
    "chest": """-0.06 0.90 0.03 0.375 0.067|-0.05 1.15 0.05 0.625 0.103|-0.04 -0.02 0.02 0.251 0.036|
-0.06 -2.25 0.00 0.016 0.004|-0.09 -1.47 0.00 0.014 0.004|-0.03 0.27 0.17 0.484 0.166|-0.05 1.63 0.18 1.100 0.229|
-0.06 2.03 0.11 1.236 0.224|-0.07 2.06 0.09 1.074 0.209|-0.06 1.92 0.06 1.270 0.197|-0.05 1.97 0.12 1.384 0.232|
-0.04 1.28 0.16 1.123 0.196|-0.06 2.12 0.08 1.335 0.228|-0.06 1.68 0.12 0.846 0.179|-0.06 1.59 0.14 0.908 0.189|
-0.07 1.93 0.15 0.863 0.214|-0.04 -0.73 0.05 0.146 0.055|-0.11 1.02 0.19 0.577 0.211|-0.02 -0.17 0.20 0.562 0.201|
-0.04 -0.7 0.06 0.157 0.063|-0.18 2.21 0.13 0.296 0.162|-0.12 1.28 0.27 0.452 0.314|-0.12 -0.83 0.00 0.005 0.002|
-0.10 -1.66 0.00 0.004 0.001|-0.11 -1.61 0.00 0.002 0.001|-0.14 -0.24 0.00 0.002 0.001|-0.14 -0.23 0.00 0.001 0.001|
-0.10 -3.06 0.00 0.000 0.000""",
    "liver": """-0.05 -0.02 0.02 0.241 0.045|-0.04 0.26 0.04 0.351 0.067|-0.02 -0.97 0.02 0.188 0.022|
-0.11 -1.53 0.00 0.001 0.000|-0.12 -1.30 0.00 0.001 0.001|-0.12 -0.51 0.00 0.016 0.007|-0.11 -0.27 0.01 0.032 0.012|
-0.01 -0.83 0.06 0.288 0.063|-0.02 -0.32 0.06 0.438 0.069|-0.02 0.02 0.08 0.532 0.085|-0.11 0.46 0.07 0.212 0.080|
-0.15 1.02 0.13 0.294 0.198|-0.04 1.05 0.11 0.887 0.164|-0.05 1.70 0.05 1.091 0.204|-0.06 1.82 0.07 1.110 0.224|
-0.05 1.50 0.06 1.036 0.181|-0.05 1.17 0.08 0.634 0.142|-0.06 1.61 0.04 0.886 0.178|-0.07 1.94 0.04 1.007 0.223|
-0.06 1.63 0.13 0.800 0.214|-0.07 1.93 0.07 0.957 0.224|-0.05 1.79 0.13 1.180 0.248|-0.26 2.86 0.01 0.054 0.038|
-0.25 3.02 0.01 0.043 0.029|-0.26 3.27 0.00 0.014 0.009|-0.24 2.45 0.01 0.023 0.015|-0.23 2.43 0.00 0.012 0.009|
-0.15 -0.55 0.00 0.002 0.001""",
    "liver_to_kidney": """-0.03 -0.38 0.02 0.256 0.038|-0.03 -0.10 0.05 0.373 0.062|-0.01 -1.31 0.02 0.203 0.018|
-0.13 -0.85 0.00 0.001 0.000|-0.14 -0.20 0.00 0.001 0.001|-0.14 0.23 0.00 0.016 0.007|-0.13 0.35 0.01 0.032 0.013|
-0.01 -0.82 0.06 0.288 0.063|-0.02 -0.31 0.07 0.440 0.070|-0.02 0.02 0.08 0.533 0.085|-0.10 0.37 0.07 0.212 0.080|
-0.21 2.18 0.13 0.295 0.198|-0.04 1.05 0.11 0.889 0.165|-0.05 1.64 0.05 1.099 0.198|-0.06 1.78 0.07 1.119 0.221|
-0.05 1.45 0.06 1.044 0.176|-0.03 0.58 0.10 0.714 0.127|-0.05 1.52 0.03 0.902 0.170|-0.06 1.84 0.04 1.025 0.214|
-0.04 1.02 0.13 0.900 0.175|-0.06 1.70 0.05 1.005 0.200|-0.05 1.69 0.13 1.195 0.241|-0.19 1.40 0.01 0.060 0.020|
-0.16 0.86 0.01 0.048 0.017|-0.20 1.73 0.00 0.016 0.006|-0.16 0.62 0.01 0.031 0.012|-0.15 0.22 0.00 0.019 0.007|
-0.09 -2.63 0.00 0.003 0.001""",
    "abdomen": """-0.04 -0.06 0.03 0.292 0.049|-0.04 0.23 0.05 0.426 0.074|-0.01 -1.07 0.02 0.225 0.022|
-0.13 -0.35 0.00 0.001 0.000|-0.16 0.97 0.00 0.001 0.001|-0.15 0.90 0.00 0.016 0.007|-0.14 0.84 0.01 0.031 0.012|
-0.02 -0.74 0.05 0.284 0.055|-0.02 -0.27 0.06 0.436 0.070|-0.02 0.08 0.07 0.528 0.079|-0.10 0.43 0.05 0.205 0.056|
-0.25 3.12 0.13 0.284 0.187|-0.04 1.07 0.11 0.885 0.162|-0.05 1.64 0.05 1.106 0.202|-0.06 1.77 0.07 1.127 0.224|
-0.05 1.44 0.06 1.051 0.178|-0.04 1.03 0.12 0.855 0.166|-0.05 1.51 0.04 0.914 0.172|-0.06 1.84 0.04 1.042 0.218|
-0.05 1.42 0.12 1.057 0.206|-0.06 1.69 0.04 1.031 0.201|-0.05 1.71 0.13 1.215 0.247|-0.20 1.89 0.02 0.110 0.037|
-0.18 1.56 0.02 0.089 0.033|-0.14 0.30 0.00 0.028 0.008|-0.17 1.27 0.02 0.057 0.022|-0.16 1.03 0.01 0.034 0.014|
-0.10 -1.87 0.00 0.005 0.002""",
}


def _parse_sahbaee() -> dict:
    out = {}
    for prot, raw in _SAHBAEE_RAW.items():
        rows = [r.split() for r in raw.replace("\n", "").split("|")]
        assert len(rows) == len(_SAHBAEE_ORGANS), prot
        out[prot] = {o: tuple(float(x) for x in r) for o, r in zip(_SAHBAEE_ORGANS, rows)}
    return out


SAHBAEE = _parse_sahbaee()
# Sahbaee 2014 Table III: effective dose per DLP (mSv/mGy·cm), k = exp(alpha * d + beta); body protocols
SAHBAEE_K = {"chest": (-0.04, -2.52), "liver": (-0.05, -2.57), "liver_to_kidney": (-0.05, -2.37),
             "abdomen": (-0.05, -2.49), "adrenals": (-0.06, -1.98), "kidneys": (-0.07, -2.10),
             "cap": (-0.05, -2.56), "abdomen_pelvis": (-0.05, -2.64), "kidneys_to_bladder": (-0.07, -2.35),
             "pelvis": (-0.06, -2.86)}
ADULT_D = (20.0, 45.0)  # average body diameters of the 58 adult models (Sahbaee 2014 Fig. 1), approximate

# Tian 2014 Tables 4 (chest) and 5 (abdominopelvic), scanner-averaged: organ -> (alpha_O, beta_O, R2, RMS).
# CTDIvol in the 16 cm phantom; zone: in = within image coverage, out = periphery/outside, dist = distributed
TIAN = {
    "chest": {
        "oesophagus": (-0.042, 0.60, 0.91, 0.042, "in"), "heart": (-0.037, 0.67, 0.93, 0.039, "in"),
        "lung": (-0.044, 0.76, 0.98, 0.025, "in"), "breast": (-0.048, 0.59, 0.51, 0.129, "in"),
        "bladder": (-0.202, -1.20, 0.73, 0.006, "out"), "brain": (-0.104, -1.75, 0.80, 0.006, "out"),
        "eyes": (-0.102, -2.33, 0.63, 0.006, "out"), "gallbladder": (-0.107, 0.93, 0.46, 0.167, "out"),
        "kidneys": (-0.073, 0.21, 0.43, 0.117, "out"), "colon": (-0.175, 0.68, 0.66, 0.056, "out"),
        "larynx_pharynx": (-0.089, 0.66, 0.57, 0.105, "out"), "liver": (-0.056, 0.65, 0.79, 0.074, "out"),
        "pancreas": (-0.089, 0.59, 0.35, 0.175, "out"), "small_intestine": (-0.155, 0.45, 0.67, 0.056, "out"),
        "spleen": (-0.056, 0.60, 0.69, 0.092, "out"), "stomach": (-0.044, 0.40, 0.35, 0.140, "out"),
        "thymus": (-0.038, 0.65, 0.90, 0.049, "out"), "thyroid": (-0.013, 0.06, 0.08, 0.127, "out"),
        "trachea": (-0.036, 0.54, 0.80, 0.061, "out"), "uterus": (-0.203, -1.17, 0.63, 0.004, "out"),
        "vagina": (-0.229, -1.07, 0.67, 0.003, "out"), "ovaries": (-0.203, -1.05, 0.58, 0.006, "out"),
        "prostate": (-0.245, -0.56, 0.82, 0.006, "out"), "testes": (-0.295, -0.36, 0.86, 0.003, "out"),
        "bone_surface": (-0.063, 0.31, 0.88, 0.042, "dist"), "red_marrow": (-0.040, -0.74, 0.72, 0.023, "dist"),
        "skin": (-0.064, -0.82, 0.54, 0.035, "dist"),
    },
    "abdomen_pelvis": {
        "adrenals": (-0.051, 0.71, 0.98, 0.023, "in"), "bladder": (-0.051, 0.73, 0.87, 0.065, "in"),
        "gallbladder": (-0.047, 0.74, 0.90, 0.052, "in"), "kidneys": (-0.045, 0.63, 0.96, 0.028, "in"),
        "colon": (-0.043, 0.68, 0.97, 0.027, "in"), "liver": (-0.045, 0.65, 0.94, 0.035, "in"),
        "pancreas": (-0.041, 0.63, 0.94, 0.034, "in"), "small_intestine": (-0.041, 0.71, 0.96, 0.030, "in"),
        "spleen": (-0.044, 0.57, 0.91, 0.045, "in"), "stomach": (-0.044, 0.65, 0.91, 0.046, "in"),
        "uterus": (-0.056, 0.79, 0.88, 0.027, "in"), "vagina": (-0.057, 0.77, 0.92, 0.018, "in"),
        "ovaries": (-0.054, 0.78, 0.85, 0.036, "in"), "prostate": (-0.053, 0.72, 0.96, 0.029, "in"),
        "testes": (-0.052, 0.87, 0.58, 0.098, "in"),
        "brain": (-0.183, -2.31, 0.75, 0.003, "out"), "breast": (-0.133, 1.30, 0.39, 0.187, "out"),
        "oesophagus": (-0.086, 0.37, 0.56, 0.092, "out"), "eyes": (-0.140, -3.60, 0.60, 0.001, "out"),
        "heart": (-0.067, 0.72, 0.77, 0.076, "out"), "larynx_pharynx": (-0.156, -0.87, 0.60, 0.019, "out"),
        "lung": (-0.077, 0.72, 0.80, 0.081, "out"), "thymus": (-0.121, 0.30, 0.56, 0.089, "out"),
        "thyroid": (-0.100, -0.92, 0.44, 0.037, "out"), "trachea": (-0.118, -0.05, 0.45, 0.084, "out"),
        "bone_surface": (-0.041, 0.13, 0.75, 0.050, "dist"), "red_marrow": (-0.016, -0.87, 0.37, 0.024, "dist"),
        "skin": (-0.066, -0.28, 0.55, 0.059, "dist"),
    },
}
PAED_D = (10.0, 25.0)

EXTRA_LABELS = {"larynx_pharynx": "Larynx-pharynx", "bone_surface": "Bone surface", "vagina": "Vagina"}

# ICRP 103 tissue weights for organ sets from these papers (single phantom: no separate male/female set)
_W = {"red_marrow": 0.12, "colon": 0.12, "lung": 0.12, "stomach": 0.12, "breast": 0.12, "bladder": 0.04,
      "oesophagus": 0.04, "liver": 0.04, "thyroid": 0.04, "bone_surface": 0.01, "brain": 0.01, "skin": 0.01}
_REMAINDER = ["adrenals", "larynx_pharynx", "gallbladder", "heart", "kidneys", "pancreas", "small_intestine", "spleen",
              "thymus"]  # + prostate / uterus; lymph nodes, muscle, oral mucosa not in the published tables


def effective_from_organs(org: dict) -> tuple[float, list[str]]:
    """ICRP 103 E for a sex-averaged organ set; returns (E, tissues missing from the published tables)."""
    e = sum(w * org.get(t, 0.0) for t, w in _W.items())
    e += 0.08 * (org.get("testes", 0.0) + org.get("ovaries", 0.0)) / 2
    rem_m = [org[t] for t in _REMAINDER + ["prostate"] if t in org]
    rem_f = [org[t] for t in _REMAINDER + ["uterus"] if t in org]
    if rem_m and rem_f:
        e += 0.12 * (sum(rem_m) / len(rem_m) + sum(rem_f) / len(rem_f)) / 2
    return e, ["salivary glands (0.01)", "lymph nodes, muscle, oral mucosa (remainder)"]


# ----------------------------------------------------------------------------------------- exam / size

def protocol_for(ev, study_text: str) -> str | None:
    """chest | abdomen | abdomen_pelvis | cap | liver | liver_to_kidney | pelvis | head | other"""
    blob = " ".join(filter(None, [ev.target_region, ev.protocol, study_text])).lower()
    region = classify_region(ev.target_region, ev.protocol) or classify_region(study_text)
    if region in ("head", "head_neck", "neck"):
        return "head"
    if region == "trunk":
        return "cap"
    if region == "chest":
        if re.search(r"abd|pelv", blob):
            return "cap"
        if re.search(r"cardiac|coronar|heart|calcium", blob):
            return "other"
        return "chest"
    if region == "abdomen":
        pel = bool(re.search(r"pelv|\bap\b|a/p|abd.?pel|urogram|stone|kub", blob))
        abd = bool(re.search(r"abd|liver|kidney|renal|pancrea", blob))
        if pel and abd:
            return "abdomen_pelvis"
        if pel:
            return "pelvis"
        if re.search(r"liver", blob) and re.search(r"kidney|renal", blob):
            return "liver_to_kidney"
        if re.search(r"liver|hepat", blob):
            return "liver"
        return "abdomen"
    return "other" if region else None


def body_size(study, ev) -> tuple[float | None, str]:
    """Average body diameter for the coefficients: geometric (effective) diameter if known, else WED."""
    d = getattr(study, "effective_diameter_cm", None)
    if d:
        return float(d), "effective diameter"
    w = getattr(ev, "wed_cm", None) or getattr(study, "wed_cm", None)
    if w:
        return float(w), "water-equivalent diameter"
    return None, "none"


def ctdi(ev, phantom_cm: int, body_exam: bool = True) -> float | None:
    """Series CTDIvol expressed in the phantom the coefficients were normalised to (factor 2 between 16 and 32 cm
    body phantoms, as used for body DLP in AAPM Report 96 / v0.7)."""
    c = ev.ctdivol_mgy
    if c is None:
        return None
    reported = 16 if (ev.phantom == "head") else 32
    if not body_exam or reported == phantom_cm:
        return c
    return c * 0.5 if (reported == 16 and phantom_cm == 32) else c * 2.0


def _rel(*parts: float) -> float:
    return math.sqrt(sum(p * p for p in parts))


# ------------------------------------------------------------------------------------------------ estimates

def _series(study):
    from .organdose import _is_localizer

    sp = study.standard_protocol
    text = " ".join(filter(None, [sp.name if sp else None, study.study_description]))
    return [ev for ev in study.events if not _is_localizer(ev) and ev.ctdivol_mgy], text


def _result(method, available, reason="", **kw) -> dict:
    out = {"method": method, "label": METHODS[method]["label"], "available": available, "reason": reason,
           "organs_mgy": {}, "organ_unc_pct": {}, "fallback_organs": [], "effective_dose_msv": None,
           "effective_source": None, "uncertainty_pct": None, "notes": [], "regions": []}
    out.update(kw)
    return out


def _fill_from_base(organs: dict, unc: dict, base: dict | None) -> list[str]:
    """Organs the method has no coefficient for: take the ICRP-method value, marked as such."""
    if not base:
        return []
    filled = []
    bunc = base.get("uncertainty_pct") or 30
    for k, v in (base.get("organs_mgy") or {}).items():
        if k not in organs:
            organs[k] = v
            unc[k] = bunc
            filled.append(k)
    return filled


def estimate_turner(study, base: dict | None) -> dict:
    evs, text = _series(study)
    if not evs:
        return _result("turner2011", False, "No CT series with CTDIvol")
    prots = [protocol_for(ev, text) for ev in evs]
    if any(p not in ("abdomen", "abdomen_pelvis", "cap", "liver", "liver_to_kidney") for p in prots):
        return _result("turner2011", False, "Turner 2011 covers abdominal exams only; this study has "
                       + ", ".join(sorted({(p or 'unknown').replace('_', '-') for p in prots})) + " series")
    organs, unc, notes = {}, {}, []
    sizes = set()
    for ev in evs:
        d, kind = body_size(study, ev)
        if d is None:
            return _result("turner2011", False, "No patient size (effective or water-equivalent diameter)")
        sizes.add(kind)
        p = math.pi * d
        pc = min(max(p, TURNER_P[0]), TURNER_P[1])
        if pc != p:
            notes.append(f"Perimeter {p:.0f} cm is outside the published models (36-125 cm): held at {pc:.0f} cm.")
        c = ctdi(ev, 32)
        for o, (a, b, r2) in TURNER.items():
            organs[o] = organs.get(o, 0.0) + c * a * math.exp(b * pc)
            unc[o] = round(100 * _rel(0.15, TCM_PCT / 100))
    if "water-equivalent diameter" in sizes:
        notes.append("Perimeter estimated as π × water-equivalent diameter (no geometric size); Turner used the "
                     "patient's measured perimeter.")
    else:
        notes.append("Perimeter estimated as π × effective diameter (a circle; a real body is elliptical, so the "
                     "true perimeter is a few per cent larger).")
    covered = list(organs)
    filled = _fill_from_base(organs, unc, base)
    e = None
    if base and base.get("organs_mgy"):
        from .organdose import _effective

        mix = dict(organs)
        e = _effective(mix, mix)
        notes.append("Effective dose combines the 7 Turner organs with ICRP-method values for the other organs.")
    notes.append("Fixed tube current coefficients; ±20 % added for tube current modulation (AAPM Report 246).")
    return _result("turner2011", True, organs_mgy=organs, organ_unc_pct=unc, fallback_organs=filled,
                   covered_organs=covered, effective_dose_msv=e,
                   effective_source="ICRP 103 from Turner organs + ICRP-method organs" if e is not None else None,
                   uncertainty_pct=round(100 * _rel(0.15, TCM_PCT / 100)), notes=notes,
                   regions=sorted({p.replace("_", "-") for p in prots}))


def estimate_duke(study, base: dict | None) -> dict:
    evs, text = _series(study)
    if not evs:
        return _result("duke", False, "No CT series with CTDIvol")
    age = study.patient_age_years
    child = age is not None and age < 18
    organs, unc, notes, prots = {}, {}, [], []
    e_k, k_ok = 0.0, True
    sizes = set()
    uncovered = []
    for ev in evs:
        p = protocol_for(ev, text)
        prots.append(p)
        d, kind = body_size(study, ev)
        if d is None:
            return _result("duke", False, "No patient size (effective or water-equivalent diameter)")
        sizes.add(kind)
        if child:
            table = TIAN.get(p if p != "abdomen" else "")
            if table is None:
                uncovered.append(p)
                continue
            dc = min(max(d, PAED_D[0]), PAED_D[1])
            if dc != d:
                notes.append(f"Diameter {d:.1f} cm is outside the paediatric models (10-25 cm): held at {dc:.0f} cm.")
            c = ctdi(ev, 16)
            for o, (a, b, r2, rms, zone) in table.items():
                h = math.exp(a * dc + b)
                organs[o] = organs.get(o, 0.0) + c * h
                rel = _rel(rms / h if h > 0 else 1.0, TCM_PCT / 100)
                unc[o] = max(unc.get(o, 0), min(round(100 * rel), 200))
        else:
            table = SAHBAEE.get(p or "")
            k = SAHBAEE_K.get(p or "")
            dc = min(max(d, ADULT_D[0]), ADULT_D[1])
            c = ctdi(ev, 32)
            if k and ev.dlp_mgycm is not None:
                dlp32 = ev.dlp_mgycm * (0.5 if ev.phantom == "head" else 1.0)
                e_k += math.exp(k[0] * dc + k[1]) * dlp32
            else:
                k_ok = False
            if table is None:
                uncovered.append(p)
                continue
            if dc != d:
                notes.append(f"Diameter {d:.1f} cm is outside the adult models (about 20-45 cm): held at {dc:.0f} cm.")
            for o, (a, b, rmse, mean, sd) in table.items():
                h = math.exp(a * dc + b)
                organs[o] = organs.get(o, 0.0) + c * h
                rounding = math.exp(0.005 * dc) - 1  # alphas printed to 0.01
                rel = _rel(rmse / mean if mean > 0 else 1.0, rounding, TCM_PCT / 100)
                unc[o] = max(unc.get(o, 0), min(round(100 * rel), 200))
    regions = sorted({(p or "unknown").replace("_", "-") for p in prots})
    if uncovered:
        why = ("Tian 2014 gives chest and abdomen-pelvis only" if child else
               "the adult fits for these exams are only in the paper's supplementary material, not openly available")
        e_note = (f"; effective dose from Sahbaee Table III k(d) × DLP is still shown: {e_k:.2f} mSv"
                  if (not child and k_ok and e_k) else "")
        return _result("duke", False, f"Not covered: {', '.join(sorted({(u or 'unknown').replace('_', '-') for u in uncovered}))} "
                       f"({why}){e_note}", effective_dose_msv=(e_k if (not child and k_ok and e_k) else None),
                       effective_source="Sahbaee 2014 Table III k(d) × DLP" if (not child and k_ok and e_k) else None,
                       regions=regions)
    organs = {k: v for k, v in organs.items() if v >= 0.01}
    if not child and k_ok and e_k:
        e, e_src = e_k, "Sahbaee 2014 Table III: k(d) × DLP"
    else:  # ICRP 103 E is sex-averaged: use both sets of gonads before dropping the other sex's organs
        e, missing = effective_from_organs(organs)
        e_src = "ICRP 103 weights on the Tian 2014 organs (missing: " + "; ".join(missing) + ")"
    sex = ((study.patient.sex if getattr(study, "patient", None) else "") or "").upper()[:1]
    other = {"M": ("ovaries", "uterus", "vagina"), "F": ("prostate", "testes")}.get(sex, ())
    for o in other:
        organs.pop(o, None)
        unc.pop(o, None)
    covered = list(organs)
    filled = _fill_from_base(organs, unc, base)
    if "water-equivalent diameter" in sizes and any(p in ("chest", "cap") for p in prots):
        notes.append("Chest size from water-equivalent diameter: the papers used geometric diameter, which is larger "
                     "in the chest (lungs), so organ doses here read high.")
    notes.append("Adult coefficients normalised to the 32 cm CTDI phantom, paediatric to the 16 cm phantom; series "
                 "CTDIvol converted where the scanner reported the other phantom (factor 2).")
    notes.append("Fixed tube current coefficients; ±20 % added for tube current modulation (AAPM Report 246).")
    in_scan = [unc[o] for o in covered if (organs.get(o, 0) >= 0.3 * max(organs[c] for c in covered))]
    return _result("duke", True, organs_mgy=organs, organ_unc_pct=unc, fallback_organs=filled, covered_organs=covered,
                   effective_dose_msv=e, effective_source=e_src,
                   uncertainty_pct=round(sorted(in_scan)[len(in_scan) // 2]) if in_scan else None,
                   notes=notes, regions=regions, population="children (Tian 2014)" if child else "adults (Sahbaee 2014)")
