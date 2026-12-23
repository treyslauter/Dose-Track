"""Phantom pictures for the scan-range panel (v0.18): simulated topograms of a reference man and woman.

Made from the whole-body CT of the Visible Human Project (U.S. National Library of Medicine), as distributed in
DICOM by the NCI Imaging Data Commons (doi:10.5281/zenodo.24544425, CC BY 4.0). Attenuation is summed through the
body from the front and from the side, which is how a CT localizer is formed; the table, padding and arms are
removed. Organ outlines are the projections of an automatic segmentation (TotalSegmentator).

The pictures are drawn in the same coordinates as the organ dose model (organdose.py): cm below the vertex of the
reference adult (176 cm male, 163 cm female). To make them agree, positions along the body are stretched piecewise
between landmarks (see "landmarks" in static/phantom/phantom.json), so an organ in the picture sits where the dose
model has it. The panel then scales the picture by the patient's height. They show where a range falls; dose
coefficients do not come from them. tools/build_phantom.py rebuilds the files.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

DIR = Path(__file__).parent / "web" / "static" / "phantom"
CREDIT = ("Phantom: Visible Human Project CT, U.S. National Library of Medicine, via NCI Imaging Data Commons "
          "(doi:10.5281/zenodo.24544425, CC BY 4.0), modified.")


@lru_cache
def _meta() -> dict:
    return json.loads((DIR / "phantom.json").read_text())


def for_display(sex: str) -> dict:
    """{"frontal"|"lateral": {url, left, width, length, organs: {key: SVG path}}} in cm at reference height."""
    return _meta()["F" if sex == "F" else "M"]["views"]
