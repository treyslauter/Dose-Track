"""CMS1074: Excessive Radiation Dose or Inadequate Image Quality for Diagnostic CT in Adults (facility level).

Source: eCQI Resource Center, CMS1074v3 (2026 reporting period), https://ecqi.healthit.gov/ecqm/hosp-inpt/2026/cms1074v3
  * proportion measure, inverse (a lower rate is better), patients aged 18 or older;
  * each CT scan needs three data elements: CT Dose and Image Quality Category (LOINC 96914-7),
    Calculated CT Global Noise (96912-1) and Calculated CT Size-Adjusted Dose (96913-9);
  * Full Body scans (LA31771-1) are excluded;
  * numerator: size-adjusted dose >= the category's dose threshold OR global noise >= its noise threshold.
  The thresholds below are copied from the measure specification.

Size-adjusted dose (AAPM 2024/2025 handouts reproducing the NQF specification):
      DA = DR * exp(-(d - dk) * beta_k)
  DR is the total exam DLP, d the patient's effective diameter, dk the expected (registry median) diameter for
  the category and beta_k the category's size coefficient (per mm). The beta_k values are taken from the AAPM
  2025 handout (Wells). The dk values are not legible in any public source we found; the one published value is
  a CMS median effective diameter of 28.1 cm (AAPM 2025, Ahmad). DoseTrack therefore ships placeholder dk values
  (28.1 cm for trunk categories, assumed values for head, neck and extremity) that a physicist should replace
  with the official values on the CMS1074 settings page.

Important limitations (also shown in the UI):
  * For official reporting CMS requires the category, noise and size-adjusted dose to come from the measure's
    translation software (Alara Imaging), with the category assigned from ICD-10 / CPT codes. DoseTrack assigns
    the category from the standard protocol (or a physicist's choice) and computes noise itself, so its rate is an
    internal estimate for finding and fixing problems before submission, not a submission.
"""

from __future__ import annotations

import csv
import io
import math
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload, object_session

from .models import CmsCategoryParam, Study

MEASURE = "CMS1074v3"
SPEC_URL = "https://ecqi.healthit.gov/ecqm/hosp-inpt/2026/cms1074v3"
FULL_BODY = "LA31771-1"
PLACEHOLDER = "Placeholder: replace with the official expected diameter"


@dataclass(frozen=True)
class Category:
    code: str
    name: str
    noise_hu: float | None
    dose_dlp: float | None
    beta_per_mm: float | None
    dk_cm: float | None
    head: bool = False


CATEGORIES: dict[str, Category] = {c.code: c for c in [
    Category("LA31752-1", "Abdomen and pelvis, low dose", 64, 598, 0.009, 28.1),
    Category("LA31753-9", "Abdomen and pelvis, routine dose", 29, 644, 0.008, 28.1),
    Category("LA31754-7", "Abdomen and pelvis, high dose", 29, 1260, 0.006, 28.1),
    Category("LA31755-4", "Cardiac, low dose", 55, 93, 0.006, 28.1),
    Category("LA31756-2", "Cardiac, routine dose", 32, 576, 0.007, 28.1),
    Category("LA31758-8", "Chest, low dose", 55, 377, 0.005, 28.1),
    Category("LA31759-6", "Chest, routine dose", 49, 377, 0.009, 28.1),
    Category("LA31761-2", "Chest or cardiac, high dose", 49, 1282, 0.000, 28.1),
    Category("LA31762-0", "Head, low dose", 115, 582, 0.011, 17.0, True),
    Category("LA31763-8", "Head, routine dose", 115, 1025, 0.006, 17.0, True),
    Category("LA31764-6", "Head, high dose", 115, 1832, 0.000, 17.0, True),
    Category("LA31765-3", "Upper or lower extremity", 73, 320, 0.008, 12.0),
    Category("LA31766-1", "Neck or cervical spine", 25, 1260, 0.004, 13.0),
    Category("LA31767-9", "Thoracic or lumbar spine", 25, 1260, 0.003, 28.1),
    Category("LA31768-7", "Chest, abdomen and pelvis together", 29, 1637, 0.007, 28.1),
    Category("LA31851-1", "Thoracic and lumbar spine together", 25, 2520, 0.003, 28.1),
    Category("LA31769-5", "Head and neck together, routine dose", 25, 2285, 0.000, 17.0, True),
    Category("LA31770-3", "Head and neck together, high dose", 25, 3092, 0.000, 17.0, True),
    Category(FULL_BODY, "Full body (excluded from the measure)", None, None, None, None),
]}

# Suggested category for each default standard protocol. The official category comes from ICD-10 + CPT codes;
# these are starting points for the physicist to review on the standard protocol page.
DEFAULT_PROTOCOL_CATEGORY = {
    "CT Head without contrast": "LA31763-8",
    "CT Head with contrast": "LA31763-8",
    "CT Head without and with contrast": "LA31764-6",
    "CT Brain perfusion": "LA31764-6",
    "CTA Head": "LA31764-6",
    "CTA Neck": "LA31766-1",
    "CTA Head and Neck": "LA31770-3",
    "CT Sinuses without contrast": "LA31762-0",
    "CT Facial bones without contrast": "LA31763-8",
    "CT Orbits": "LA31763-8",
    "CT Temporal bones": "LA31763-8",
    "CT Neck with contrast": "LA31766-1",
    "CT Neck without contrast": "LA31766-1",
    "CT Cervical spine without contrast": "LA31766-1",
    "CT Thoracic spine without contrast": "LA31767-9",
    "CT Lumbar spine without contrast": "LA31767-9",
    "CT Chest without contrast": "LA31759-6",
    "CT Chest with contrast": "LA31759-6",
    "CT Chest high resolution (HRCT)": "LA31759-6",
    "CT Chest low-dose lung cancer screening": "LA31758-8",
    "CTA Chest pulmonary embolism": "LA31759-6",
    "CT Abdomen and pelvis without contrast": "LA31753-9",
    "CT Abdomen and pelvis with contrast": "LA31753-9",
    "CT Abdomen and pelvis without and with contrast": "LA31754-7",
    "CT Abdomen without contrast": "LA31753-9",
    "CT Abdomen with contrast": "LA31753-9",
    "CT Pelvis without contrast": "LA31753-9",
    "CT Pelvis with contrast": "LA31753-9",
    "CT Renal stone (abdomen and pelvis, low dose)": "LA31752-1",
    "CT Urogram": "LA31754-7",
    "CT Chest, abdomen and pelvis with contrast": "LA31768-7",
    "CT Chest, abdomen and pelvis without contrast": "LA31768-7",
    "CTA Chest, abdomen and pelvis (aorta)": "LA31768-7",
    "CT Cardiac calcium score": "LA31755-4",
    "CTA Coronary arteries": "LA31756-2",
    "CT Colonography": "LA31752-1",
    "CT Enterography": "LA31753-9",
    "CT Trauma whole body": FULL_BODY,
    "CT Lower extremity": "LA31765-3",
    "CT Upper extremity": "LA31765-3",
}


def category_choices() -> list[tuple[str, str]]:
    return [(c.code, c.name) for c in CATEGORIES.values()]


def seed_params(session: Session) -> int:
    have = {p.code for p in session.scalars(select(CmsCategoryParam))}
    n = 0
    for c in CATEGORIES.values():
        if c.code in have or c.beta_per_mm is None:
            continue
        src = "beta: AAPM 2025 handout (Wells); dk: " + (
            "CMS median effective diameter 28.1 cm (AAPM 2025, Ahmad)" if c.dk_cm == 28.1 else PLACEHOLDER)
        session.add(CmsCategoryParam(code=c.code, beta_per_mm=c.beta_per_mm, expected_diameter_cm=c.dk_cm,
                                     source=src))
        n += 1
    session.flush()
    return n


def seed_protocol_categories(session: Session) -> int:
    from .models import StandardProtocol

    n = 0
    for sp in session.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT")):
        if sp.cms_category is None and sp.name in DEFAULT_PROTOCOL_CATEGORY:
            sp.cms_category = DEFAULT_PROTOCOL_CATEGORY[sp.name]
            n += 1
    session.flush()
    return n


def params(session: Session) -> dict[str, CmsCategoryParam]:
    return {p.code: p for p in session.scalars(select(CmsCategoryParam))}


def size_adjusted_dlp(dlp: float, d_cm: float, beta_per_mm: float, dk_cm: float) -> float:
    return dlp * math.exp(-((d_cm - dk_cm) * 10.0) * beta_per_mm)


def _age(st: Study) -> float | None:
    if st.patient_age_years is not None:
        return st.patient_age_years
    bd = st.patient.birth_date if st.patient else None
    if bd and st.study_datetime:
        return (st.study_datetime.date() - bd).days / 365.25
    return None


def patient_diameter(st: Study) -> tuple[float | None, str]:
    if st.effective_diameter_cm:
        return st.effective_diameter_cm, f"effective diameter ({st.effective_diameter_source or 'image'})"
    if st.wed_cm:
        return st.wed_cm, f"water-equivalent diameter used in place of effective diameter ({st.wed_source})"
    return None, ""


def update_study(st: Study, session: Session | None = None, prm: dict | None = None) -> str | None:
    """Assign the CMS category and compute size-adjusted dose and pass/fail for one CT study."""
    if st.modality != "CT":
        return None
    session = session or object_session(st)
    if st.cms_category_source != "manual":
        sp = st.standard_protocol
        st.cms_category = sp.cms_category if sp is not None else None
        st.cms_category_source = "protocol" if st.cms_category else None
    st.cms_size_adjusted_dlp = None
    age = _age(st)
    cat = CATEGORIES.get(st.cms_category or "")
    if age is not None and age < 18:
        st.cms_status, st.cms_detail = "excluded", "Under 18: the measure covers adults only"
        return st.cms_status
    if cat is None:
        st.cms_status, st.cms_detail = "incomplete", "No CT category: map the exam to a standard protocol that has one"
        return st.cms_status
    if cat.code == FULL_BODY:
        st.cms_status, st.cms_detail = "excluded", "Full body scans are excluded from the measure"
        return st.cms_status
    if prm is None and session is not None:
        prm = params(session)
    p = (prm or {}).get(cat.code)
    beta = p.beta_per_mm if p else cat.beta_per_mm
    dk = p.expected_diameter_cm if p else cat.dk_cm
    d, d_note = patient_diameter(st)
    missing = []
    if st.dlp_total_mgycm is None:
        missing.append("DLP")
    if d is None:
        missing.append("patient diameter")
    if st.global_noise_hu is None:
        missing.append("global noise (needs CT images)")
    if d is not None and st.dlp_total_mgycm is not None:
        st.cms_size_adjusted_dlp = round(size_adjusted_dlp(st.dlp_total_mgycm, d, beta, dk), 1)
    if missing:
        st.cms_status = "incomplete"
        st.cms_detail = "Missing " + ", ".join(missing)
        return st.cms_status
    reasons = []
    if st.cms_size_adjusted_dlp >= cat.dose_dlp:
        reasons.append(f"size-adjusted DLP {st.cms_size_adjusted_dlp:,.0f} ≥ {cat.dose_dlp:,.0f} mGy·cm")
    if st.global_noise_hu >= cat.noise_hu:
        reasons.append(f"global noise {st.global_noise_hu:.1f} ≥ {cat.noise_hu:.0f} HU")
    st.cms_status = "fail" if reasons else "pass"
    basis = (f"DLP {st.dlp_total_mgycm:,.0f} × exp(−({d:.1f} − {dk:.1f}) cm × 10 × {beta}) using {d_note}")
    st.cms_detail = ("Out of range: " + "; ".join(reasons) if reasons else "Within both thresholds") + f". {basis}"
    return st.cms_status


def recompute_all(session: Session) -> int:
    n = 0
    prm = params(session)
    for st in session.scalars(select(Study).where(Study.modality == "CT")):
        update_study(st, session, prm)
        n += 1
    session.flush()
    return n


# ----------------------------------------------------------------------------- report


def _period_query(session: Session, start: date, end: date, device_id: int | None = None):
    q = (select(Study).options(joinedload(Study.device), joinedload(Study.patient))
         .where(Study.modality == "CT", Study.study_datetime >= datetime.combine(start, time.min),
                Study.study_datetime <= datetime.combine(end, time.max)))
    if device_id:
        q = q.where(Study.device_id == device_id)
    return session.scalars(q.order_by(Study.study_datetime)).unique().all()


def report(session: Session, start: date, end: date, device_id: int | None = None) -> dict:
    studies = _period_query(session, start, end, device_id)
    prm = params(session)
    for st in studies:  # categories follow protocol mapping changes, so refresh before counting
        update_study(st, session, prm)
    session.flush()
    by_cat: dict[str, dict] = {}
    by_dev: dict[str, dict] = defaultdict(lambda: {"den": 0, "num": 0})
    status_counts = defaultdict(int)
    incomplete_reasons = defaultdict(int)
    for st in studies:
        status_counts[st.cms_status or "incomplete"] += 1
        if st.cms_status == "incomplete":
            for r in (st.cms_detail or "").replace("Missing ", "").split(", "):
                incomplete_reasons[r] += 1
        if st.cms_status not in ("pass", "fail"):
            continue
        c = by_cat.setdefault(st.cms_category, {"den": 0, "num": 0, "dose_fail": 0, "noise_fail": 0,
                                                "sadlp": [], "noise": []})
        cat = CATEGORIES[st.cms_category]
        c["den"] += 1
        c["num"] += st.cms_status == "fail"
        c["dose_fail"] += (st.cms_size_adjusted_dlp or 0) >= cat.dose_dlp
        c["noise_fail"] += (st.global_noise_hu or 0) >= cat.noise_hu
        c["sadlp"].append(st.cms_size_adjusted_dlp)
        c["noise"].append(st.global_noise_hu)
        d = by_dev[st.device.label if st.device else "?"]
        d["den"] += 1
        d["num"] += st.cms_status == "fail"
    rows = []
    for code, c in by_cat.items():
        cat = CATEGORIES[code]
        rows.append({"code": code, "name": cat.name, "noise_thr": cat.noise_hu, "dose_thr": cat.dose_dlp,
                     "den": c["den"], "num": c["num"], "rate": c["num"] / c["den"] * 100,
                     "dose_fail": c["dose_fail"], "noise_fail": c["noise_fail"],
                     "sadlp_median": sorted(c["sadlp"])[len(c["sadlp"]) // 2],
                     "noise_median": sorted(c["noise"])[len(c["noise"]) // 2]})
    rows.sort(key=lambda r: list(CATEGORIES).index(r["code"]))
    den = sum(r["den"] for r in rows)
    num = sum(r["num"] for r in rows)
    devices = sorted(({"name": k, "den": v["den"], "num": v["num"], "rate": v["num"] / v["den"] * 100}
                      for k, v in by_dev.items()), key=lambda r: -r["rate"])
    return {"start": start, "end": end, "rows": rows, "den": den, "num": num,
            "rate": (num / den * 100) if den else None, "total": len(studies), "status": dict(status_counts),
            "incomplete_reasons": sorted(incomplete_reasons.items(), key=lambda x: -x[1]), "devices": devices}


def failing_studies(session: Session, start: date, end: date, device_id: int | None = None, limit: int = 200):
    return [s for s in _period_query(session, start, end, device_id) if s.cms_status == "fail"][-limit:][::-1]


EXPORT_COLUMNS = ["accession_number", "study_date", "device", "standard_protocol", "cms_category_code",
                  "cms_category", "category_source", "age_years", "dlp_mgycm", "diameter_cm", "diameter_kind",
                  "size_adjusted_dlp", "dose_threshold", "global_noise_hu", "noise_threshold", "status", "detail"]


def export_csv(session: Session, start: date, end: date, device_id: int | None = None) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_COLUMNS)
    for st in _period_query(session, start, end, device_id):
        cat = CATEGORIES.get(st.cms_category or "")
        d, kind = patient_diameter(st)
        sp = st.standard_protocol
        age = _age(st)
        w.writerow([st.accession_number or "", f"{st.study_datetime:%Y-%m-%d}", st.device.label if st.device else "",
                    sp.name if sp else "", st.cms_category or "", cat.name if cat else "",
                    st.cms_category_source or "", f"{age:.0f}" if age is not None else "",
                    round(st.dlp_total_mgycm, 1) if st.dlp_total_mgycm is not None else "", d or "", kind.split(" (")[0] if kind else "",
                    st.cms_size_adjusted_dlp or "", cat.dose_dlp if cat and cat.dose_dlp else "",
                    st.global_noise_hu or "", cat.noise_hu if cat and cat.noise_hu else "",
                    st.cms_status or "", st.cms_detail or ""])
    return buf.getvalue()
