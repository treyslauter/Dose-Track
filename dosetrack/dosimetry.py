"""Derived dosimetry: body-region classification and CT effective dose estimates.

Effective dose (E = k x DLP) uses the region-specific conversion coefficients of
AAPM Report 96 (2008), Table 3. These are population estimates for comparison and trending,
NOT patient-specific doses, and the app labels them as estimates everywhere.
"""

from __future__ import annotations

import re

# k-factors, mSv / (mGy*cm). Pediatric values assume the 16 cm phantom for head and 32 cm for body
# as in AAPM Report 96.  Keys: region -> list of (age upper bound in years, k)
K_FACTORS: dict[str, list[tuple[float, float]]] = {
    # combined head and neck exams (e.g. CTA head and neck), AAPM Report 96 "head & neck" row
    "head_neck": [(0.5, 0.013), (3, 0.0085), (7.5, 0.0057), (15, 0.0042), (999, 0.0031)],
    "head": [(0.5, 0.011), (3, 0.0067), (7.5, 0.0040), (15, 0.0032), (999, 0.0021)],
    "neck": [(0.5, 0.017), (3, 0.012), (7.5, 0.011), (15, 0.0079), (999, 0.0059)],
    "chest": [(0.5, 0.039), (3, 0.026), (7.5, 0.018), (15, 0.013), (999, 0.014)],
    "abdomen": [(0.5, 0.049), (3, 0.030), (7.5, 0.020), (15, 0.015), (999, 0.015)],
    "trunk": [(0.5, 0.044), (3, 0.028), (7.5, 0.019), (15, 0.014), (999, 0.015)],
    "extremity": [(999, 0.0008)],
}

_REGION_PATTERNS = [
    ("head_neck", r"head.{0,12}(neck|carotid)|(neck|carotid).{0,12}head|brain.{0,12}neck|\bh/?n\b|arch.{0,6}(to|-).{0,6}vertex"),
    ("head", r"head|brain|skull|cran|sinus|orbit|facial|face|\biacs?\b|temporal|cerebr|neuro|perfusion|stroke"),
    ("neck", r"neck|cervical|c-?spine|thyroid|larynx|carotid"),
    ("trunk", r"entire body|whole body|chest.*abd|thorax.*abd|\bcap\b|\btap\b|c/a/p|trauma|pan.?scan"),
    ("chest", r"chest|thora|lung|pulm|cardiac|heart|coronary|\bpe\b|aort.*arch|t-?spine"),
    ("abdomen", r"abd|pelvi|liver|kidney|renal|uro|colon|lumbar|l-?spine|pancrea|hip|sacr"),
    ("extremity", r"extrem|knee|ankle|foot|feet|leg|femur|tibia|arm|elbow|wrist|hand|shoulder"),
]


def classify_region(*texts: str | None, phantom: str | None = None) -> str | None:
    blob = " ".join(t for t in texts if t).lower()
    for region, pat in _REGION_PATTERNS:
        if re.search(pat, blob):
            return region
    if phantom == "head":
        return "head"
    if phantom == "body":
        return "trunk"
    return None


def k_factor(region: str | None, age_years: float | None) -> float | None:
    if region is None:
        return None
    table = K_FACTORS.get(region)
    if not table:
        return None
    age = 30.0 if age_years is None else age_years
    for upper, k in table:
        if age < upper:
            return k
    return table[-1][1]


HEAD_REGIONS = {"head", "head_neck"}  # head-type for SSDE, head alert rules and organ-dose ranges


def is_head_region(target_region: str | None, protocol: str | None, phantom: str | None) -> bool:
    region = classify_region(target_region, protocol, phantom=None)
    return region in HEAD_REGIONS or (region is None and phantom == "head")


# AAPM Report 96 normalises head (and neck) k-factors to the 16 cm phantom and every trunk k-factor, pediatric
# included, to the 32 cm phantom. Scanners often report pediatric body DLP in the 16 cm phantom; applying a 32 cm
# k-factor to it overstates E about 2-2.5x. CTDIvol(32 cm) / CTDIvol(16 cm) is about 0.40-0.50 at 120 kVp; 0.5 is
# used (errs slightly high). A physicist can replace it with the measured CTDIw ratio of their scanners.
BODY_DLP_16_TO_32 = 0.5
BODY_REGIONS = {"chest", "abdomen", "trunk"}


def ct_event_effective_dose(dlp: float | None, target_region, protocol, phantom, age) -> float | None:
    if not dlp:
        return None
    region = classify_region(target_region, protocol, phantom=phantom)
    k = k_factor(region, age)
    if not k:
        return None
    if region in BODY_REGIONS and phantom == "head":
        dlp = dlp * BODY_DLP_16_TO_32
    return dlp * k


# ----------------------------------------------------------------------------- bolus tracking / monitoring series

MONITORING_PATTERN = re.compile(
    r"monitor|bolus|track|smart ?prep|sure ?start|care ?bolus|premon|test ?inj|timing|trigger|\bprep\b|"
    r"auto ?trig|bolus ?pro",
    re.IGNORECASE,
)
_NOT_MONITORING = re.compile(r"perf|biops|interven|drain|fluoro|guid", re.IGNORECASE)


VOLUME_COLLIMATION_MM = 80.0  # wide-detector volume scans (Canon ONE, GE Revolution: 80-160 mm) are diagnostic


def is_monitoring_series(protocol: str | None, acquisition_type: str | None, ctdivol_mgy: float | None,
                         total_collimation_mm: float | None = None) -> bool:
    """Bolus-tracking, contrast-monitoring or test-bolus series.

    These scan one table position repeatedly at very low mA to time the contrast injection. Their CTDIvol
    describes a few slices, not the scanned volume, so adding it to the helical series' CTDIvol (the
    "summed CTDIvol" alert) overstates dose. Recognised by vendor names (SmartPrep, SureStart, CARE Bolus,
    Bolus Pro, monitoring, tracking) or a stationary acquisition that is not perfusion or interventional.
    """
    text = protocol or ""
    if _NOT_MONITORING.search(text):
        return False
    if MONITORING_PATTERN.search(text):
        return True
    acq = (acquisition_type or "").lower()
    if total_collimation_mm is not None and total_collimation_mm >= VOLUME_COLLIMATION_MM:
        # a wide-beam stationary acquisition is a volume scan (head, cardiac, perfusion), not bolus tracking
        return False
    return acq.startswith("stationary") and (ctdivol_mgy is None or ctdivol_mgy < 100)
