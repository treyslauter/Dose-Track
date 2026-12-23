"""CT dose what-if simulator.

Starting point: an existing exam (its main series) or typical values. Change kVp, tube current-time product,
tube current modulation strength, scan range and patient size; see CTDIvol, DLP, SSDE, organ doses,
effective dose, image noise and the CMS1074 result before and after.

Models (approximate, for teaching and protocol planning, not a substitute for phantom measurement):
  * kVp at fixed mAs:        CTDIvol proportional to (kVp / 120)^2.6   (published range about 2.5-2.8)
  * mAs:                     CTDIvol proportional to mAs
  * tube current modulation: CTDIvol(d) = CTDIvol(d0) * exp(b * (d - d0)); b per cm by strength:
                             off 0, weak 0.05, average 0.08, strong 0.12. Constant noise would need about
                             0.19 per cm (water attenuation at ~70 keV); vendors deliberately modulate less.
  * noise:                   N proportional to exp(mu * d / 2) / sqrt(CTDIvol), with
                             mu = 0.19 * (120 / kVp)^0.2 per cm (higher attenuation at low kVp). Iodine contrast
                             gains at low kVp are not modelled.
  * SSDE:                    AAPM 204/220/293 conversion factors
  * organ / effective dose:  DoseTrack's organ-dose provider (ICRP reference phantoms, per SSDE) and
                             DLP x k (AAPM 96). Organ coefficients assume the standard scan range for the region,
                             so changing scan length changes DLP and E (DLP x k) but not organ doses.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from types import SimpleNamespace

from .dosimetry import ct_event_effective_dose
from .ecqm import CATEGORIES, size_adjusted_dlp
from .organdose import PROVIDERS
from .ssde import conversion_factor

REGIONS = {
    "head": ("Head", "Brain", "head", 16.0, 17.0, "LA31763-8"),
    "chest": ("Chest", "Chest", "body", 32.0, 30.0, "LA31759-6"),
    "abdpel": ("Abdomen and pelvis", "Abdomen and Pelvis", "body", 45.0, 30.0, "LA31753-9"),
    "cap": ("Chest, abdomen and pelvis", "Chest, Abdomen and Pelvis", "body", 65.0, 30.0, "LA31768-7"),
}
TCM = {"off": 0.0, "weak": 0.05, "average": 0.08, "strong": 0.12}
KVP_EXP = 2.6
KVPS = (70, 80, 90, 100, 110, 120, 130, 140, 150)
TYPICAL_CTDI = {"head": 55.0, "chest": 10.0, "abdpel": 13.0, "cap": 12.0}
TYPICAL_NOISE = {"head": 6.0, "chest": 13.0, "abdpel": 12.0, "cap": 12.0}


@dataclass
class Scenario:
    region: str = "abdpel"
    kvp: float = 120
    mas_pct: float = 100
    tcm: str = "average"
    length_cm: float = 45
    diameter_cm: float = 30
    age: float = 50
    sex: str = "F"
    cms_category: str | None = None


@dataclass
class Baseline:
    region: str = "abdpel"
    ctdivol_mgy: float = 13.0  # main series
    kvp: float = 120
    length_cm: float = 45
    diameter_cm: float = 30
    noise_hu: float | None = None
    age: float = 50
    sex: str = "F"
    cms_category: str | None = None
    source: str = "typical values"
    study_id: int | None = None
    notes: list[str] = field(default_factory=list)

    def scenario(self) -> Scenario:
        return Scenario(region=self.region, kvp=self.kvp, length_cm=self.length_cm, diameter_cm=self.diameter_cm,
                        age=self.age, sex=self.sex, cms_category=self.cms_category)


def typical(region: str = "abdpel") -> Baseline:
    r = REGIONS.get(region, REGIONS["abdpel"])
    return Baseline(region=region, ctdivol_mgy=TYPICAL_CTDI.get(region, 12.0), length_cm=r[3], diameter_cm=r[4],
                    noise_hu=TYPICAL_NOISE.get(region), cms_category=r[5],
                    notes=["Typical adult values, not from an exam."])


def from_study(st) -> Baseline | None:
    """Baseline from an exam's main (highest CTDIvol, non-monitoring) series."""
    main = [e for e in st.events if e.ctdivol_mgy and e.ctdivol_mgy >= 0.5 and not e.is_monitoring
            and "constant angle" not in (e.ct_acquisition_type or "").lower()]
    if not main:
        return None
    ev = max(main, key=lambda e: e.ctdivol_mgy)
    from .organdose import _event_regions

    regs, _ = _event_regions(ev, " ".join(filter(None, [st.study_description])))
    region = "cap" if regs == ["chest", "abdpel"] else (regs[0] if regs else "abdpel")
    r = REGIONS[region]
    d = st.effective_diameter_cm or st.wed_cm or r[4]
    notes = [] if (st.effective_diameter_cm or st.wed_cm) else ["Patient size unknown: reference size assumed."]
    length = (ev.scanning_length_mm / 10) if ev.scanning_length_mm else (
        ev.dlp_mgycm / ev.ctdivol_mgy if ev.dlp_mgycm else r[3])
    sex = (st.patient.sex or "F").upper()[:1] if st.patient else "F"
    return Baseline(region=region, ctdivol_mgy=ev.ctdivol_mgy, kvp=ev.kvp or 120, length_cm=round(length, 1),
                    diameter_cm=round(d, 1), noise_hu=st.global_noise_hu, age=st.patient_age_years or 50,
                    sex=sex if sex in ("M", "F") else "F", cms_category=st.cms_category or r[5],
                    source=f"exam {st.accession_number or st.id}: {ev.protocol or 'main series'}", study_id=st.id,
                    notes=notes)


def _mu(kvp: float) -> float:
    return 0.19 * (120.0 / kvp) ** 0.2


def _organs(region: str, ctdivol: float, ssde_val: float, age: float, sex: str):
    r = REGIONS[region]
    ev = SimpleNamespace(target_region=r[1], protocol=r[0], ct_acquisition_type="Spiral Acquisition",
                         ctdivol_mgy=ctdivol, ssde_mgy=ssde_val, phantom=r[2], is_monitoring=False)
    study = SimpleNamespace(modality="CT", standard_protocol=None, study_description=f"CT {r[0]}",
                            patient_age_years=age, patient=SimpleNamespace(sex=sex), events=[ev])
    return PROVIDERS["icrp-ref"].estimate(study)


def evaluate(base: Baseline, sc: Scenario) -> dict:
    r = REGIONS.get(sc.region, REGIONS["abdpel"])
    head = sc.region == "head"
    phantom = r[2]
    b = TCM.get(sc.tcm, 0.08)
    ctdi = (base.ctdivol_mgy * (sc.mas_pct / 100.0) * (sc.kvp / base.kvp) ** KVP_EXP
            * math.exp(b * (sc.diameter_cm - base.diameter_cm)))
    if sc.region != base.region:
        # different body region: start from typical dose for that region at the same relative settings
        ctdi = TYPICAL_CTDI[sc.region] * (sc.mas_pct / 100.0) * (sc.kvp / 120.0) ** KVP_EXP * math.exp(
            b * (sc.diameter_cm - r[4]))
    out = _result(ctdi, sc.kvp, sc.length_cm, sc.diameter_cm, sc.region, sc.age, sc.sex, head, phantom,
                  sc.cms_category)
    ref = _result(base.ctdivol_mgy, base.kvp, base.length_cm, base.diameter_cm, base.region, base.age, base.sex,
                  base.region == "head", REGIONS[base.region][2], base.cms_category)
    # noise relative to the baseline
    if base.noise_hu:
        n0 = base.noise_hu
        rel = (math.sqrt(base.ctdivol_mgy / ctdi) * (base.kvp / sc.kvp) ** 0.4
               * math.exp(_mu(sc.kvp) * sc.diameter_cm / 2 - _mu(base.kvp) * base.diameter_cm / 2))
        ref["noise_hu"] = round(n0, 1)
        out["noise_hu"] = round(n0 * rel, 1) if sc.region == base.region else None
    for res in (ref, out):
        cat = CATEGORIES.get(res["cms_category"] or "")
        if cat and cat.noise_hu and res.get("noise_hu") is not None and res["cms_status"] != "excluded":
            if res["noise_hu"] >= cat.noise_hu:
                res["cms_status"] = "fail"
                res["cms_reasons"].append(f"noise ≥ {cat.noise_hu:g} HU")
    changes = {}
    for k in ("ctdivol_mgy", "dlp_mgycm", "ssde_mgy", "e_icrp103_msv", "e_dlp_msv", "noise_hu"):
        a, bb = ref.get(k), out.get(k)
        changes[k] = round((bb / a - 1) * 100) if a and bb is not None else None
    return {"baseline": ref, "scenario": out, "changes": changes, "inputs": asdict(sc), "base": asdict(base)}


def _result(ctdi, kvp, length, d, region, age, sex, head, phantom, cms_category) -> dict:
    f = conversion_factor(d, phantom, head)
    ssde_val = ctdi * f if f else None
    dlp = ctdi * length
    od = _organs(region, ctdi, ssde_val, age, sex) if ssde_val else None
    e_dlp = ct_event_effective_dose(dlp, REGIONS[region][1], REGIONS[region][0], phantom, age)
    res = {"ctdivol_mgy": round(ctdi, 2), "dlp_mgycm": round(dlp, 1), "ssde_mgy": round(ssde_val, 2) if ssde_val else None,
           "kvp": kvp, "length_cm": length, "diameter_cm": d,
           "e_icrp103_msv": round(od.effective_dose_msv, 2) if od and od.effective_dose_msv else None,
           "e_dlp_msv": round(e_dlp, 2) if e_dlp else None,
           "organs": dict(sorted(od.organs_mgy.items(), key=lambda kv: -kv[1])) if od else {},
           "cms_category": cms_category, "cms_sadlp": None, "cms_status": None, "cms_reasons": []}
    cat = CATEGORIES.get(cms_category or "")
    if cat and cat.dose_dlp and age >= 18:
        sadlp = size_adjusted_dlp(dlp, d, cat.beta_per_mm, cat.dk_cm)
        res["cms_sadlp"] = round(sadlp, 0)
        res["cms_status"] = "pass"
        if sadlp >= cat.dose_dlp:
            res["cms_status"] = "fail"
            res["cms_reasons"].append(f"size-adjusted DLP ≥ {cat.dose_dlp:g}")
    elif age < 18:
        res["cms_status"] = "excluded"
    return res


def parse(form, base: Baseline) -> Scenario:
    def f(k, default, lo, hi):
        try:
            v = float(form.get(k, default))
        except (TypeError, ValueError):
            v = default
        return min(max(v, lo), hi)

    region = form.get("region") if form.get("region") in REGIONS else base.region
    tcm = form.get("tcm") if form.get("tcm") in TCM else "average"
    sex = form.get("sex") if form.get("sex") in ("M", "F") else base.sex
    cat = form.get("cms_category") if form.get("cms_category") in CATEGORIES else (
        base.cms_category if region == base.region else REGIONS[region][5])
    return Scenario(region=region, kvp=f("kvp", base.kvp, 70, 150), mas_pct=f("mas_pct", 100, 10, 400),
                    tcm=tcm, length_cm=f("length_cm", base.length_cm if region == base.region else REGIONS[region][3], 2, 200),
                    diameter_cm=f("diameter_cm", base.diameter_cm, 8, 60), age=f("age", base.age, 0, 110),
                    sex=sex, cms_category=cat)
