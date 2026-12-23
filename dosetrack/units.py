"""Normalisation of the many unit spellings vendors put in RDSR measurement units.

Real-world examples seen in RDSRs: "Gy.m2", "Gym2", "dGy.cm2", "mGy", "mGycm", "mGy.cm", "uGy.m2".
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import re

log = logging.getLogger(__name__)

# v0.15: unit problems are collected per report (not only logged) so they show on the study and System pages
_ISSUES: contextvars.ContextVar[list | None] = contextvars.ContextVar("unit_issues", default=None)


@contextlib.contextmanager
def collect():
    """Collect unknown-unit messages raised while parsing one report."""
    lst: list[str] = []
    tok = _ISSUES.set(lst)
    try:
        yield lst
    finally:
        _ISSUES.reset(tok)


def _unknown(kind: str, unit, assumed: str) -> None:
    msg = f"Unknown {kind} unit {unit!r}, assumed {assumed}"
    log.warning(msg)
    lst = _ISSUES.get()
    if lst is not None and msg not in lst:
        lst.append(msg)

_PREFIX = {"": 1.0, "d": 1e-1, "c": 1e-2, "m": 1e-3, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "n": 1e-9, "k": 1e3}


def _clean(unit: str | None) -> str:
    if not unit:
        return ""
    u = unit.strip().replace("·", "").replace("*", "").replace(".", "").replace(" ", "")
    u = u.replace("^2", "2").replace("²", "2")
    return u


def _match(u: str, base: str) -> float | None:
    """Return the SI-prefix factor if `u` is `<prefix><base>` (base case sensitive for Gy)."""
    m = re.fullmatch(r"([dcmuµμnk]?)" + base, u)
    if m:
        return _PREFIX[m.group(1)]
    return None


def to_gy(value: float, unit: str | None) -> float:
    u = _clean(unit)
    if not u:
        return value
    f = _match(u, "Gy") or _match(u.lower().replace("gy", "Gy"), "Gy")
    if f is None:
        _unknown("dose", unit, "Gy")
        return value
    return value * f


def to_mgy(value: float, unit: str | None) -> float:
    if not _clean(unit):
        return value
    return to_gy(value, unit) * 1e3


def to_gycm2(value: float, unit: str | None) -> float:
    """Kerma-area product to Gy*cm^2."""
    u = _clean(unit).replace("gy", "Gy").replace("GY", "Gy")
    if not u:
        return value * 1e4  # DICOM default unit is Gy.m2
    m = re.fullmatch(r"([dcmuµμ]?)Gy([dcmuµμ]?)m2", u)
    if not m:
        _unknown("KAP", unit, "Gy.m2")
        return value * 1e4
    dose_f = _PREFIX[m.group(1)]
    len_f = _PREFIX[m.group(2)]  # prefix of metre
    area_f_m2 = len_f**2  # area unit in m^2
    return value * dose_f * area_f_m2 * 1e4


def to_mgycm(value: float, unit: str | None) -> float:
    u = _clean(unit).replace("gy", "Gy").replace("GY", "Gy")
    if not u:
        return value
    m = re.fullmatch(r"([dcmuµμ]?)Gy([dcmuµμ]?)m", u)
    if not m:
        _unknown("DLP", unit, "mGy.cm")
        return value
    dose_f = _PREFIX[m.group(1)]
    len_f = _PREFIX[m.group(2)]
    return value * dose_f * 1e3 * len_f * 1e2


def to_seconds(value: float, unit: str | None) -> float:
    u = _clean(unit).lower()
    if u in ("", "s", "sec"):
        return value
    if u == "ms":
        return value / 1000.0
    if u in ("min", "mins"):
        return value * 60.0
    if u in ("h", "hr"):
        return value * 3600.0
    if u in ("us", "µs"):
        return value / 1e6
    _unknown("time", unit, "s")
    return value


def to_mm(value: float, unit: str | None) -> float:
    u = _clean(unit).lower()
    if u in ("", "mm"):
        return value
    if u == "cm":
        return value * 10
    if u == "m":
        return value * 1000
    _unknown("length", unit, "mm")
    return value


def to_cm(value: float, unit: str | None) -> float:
    """Lengths default to cm when unitless (diameters are usually reported in cm)."""
    u = _clean(unit).lower()
    if u in ("", "cm"):
        return value
    if u == "mm":
        return value / 10
    if u == "m":
        return value * 100
    _unknown("length", unit, "cm")
    return value


def to_cm2(value: float, unit: str | None) -> float:
    """Areas: DICOM Collimated Field Area is in m2."""
    u = _clean(unit).lower().replace("^", "")
    if u in ("m2",):
        return value * 1e4
    if u in ("cm2",):
        return value
    if u in ("mm2",):
        return value / 100
    if u == "":
        return value * 1e4
    _unknown("area", unit, "cm2")
    return value
