"""Registry benchmarking: Leapfrog pediatric CT dose report, ACR DIR-style export, facility comparison.

Leapfrog Hospital Survey, Section 8B "Pediatric Computed Tomography (CT) Radiation Dose" (NQF #2820,
developed at UCSF):
  * routine head and routine abdomen/pelvis CT in patients under 18;
  * five age strata: <1, 1-4, 5-9, 10-14, 15-17 years;
  * dose metric: dose-length product (DLP); head exams on the 16 cm phantom, abdomen/pelvis on the 32 cm;
  * hospitals report the 25th, 50th and 75th percentile DLP for each exam type and age stratum over a
    12-month reporting period; strata with fewer than 10 exams are not reported;
  * Leapfrog scores the values against national benchmarks (75th percentile DLP from the UCSF International
    CT Dose Registry). Those benchmark numbers are published in Leapfrog's scoring algorithm document each
    survey cycle; enter them on the Benchmarks page so the report can compare against them.
Exams are taken from the standard protocols flagged with a registry group ("head" / "abdomen_pelvis").
"""

from __future__ import annotations

import csv
import hashlib
import io
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import Device, ProtocolMapping, RegistryBenchmark, StandardProtocol, Study

AGE_STRATA = [("<1", 0, 1), ("1-4", 1, 5), ("5-9", 5, 10), ("10-14", 10, 15), ("15-17", 15, 18)]
EXAMS = [("head", "Routine head", "head"), ("abdomen_pelvis", "Routine abdomen/pelvis", "body")]
MIN_N = 10


def reporting_periods(today: date | None = None) -> list[tuple[str, date, date]]:
    """Leapfrog reporting periods: 12 months ending Dec 31 (surveys before Sept 1) or June 30 (from Sept 1)."""
    t = today or date.today()
    out = []
    for y in (t.year, t.year - 1):
        for end in (date(y, 12, 31), date(y, 6, 30)):
            if end <= t:
                start = date(end.year - 1, end.month, end.day) + timedelta(days=1)
                out.append((f"12 months ending {end:%b %d, %Y}", start, end))
    out.sort(key=lambda p: p[2], reverse=True)
    out = out[:3]
    out.append(("Last 12 months (rolling, for monitoring)", date(t.year - 1, t.month, min(t.day, 28)), t))
    return out


def _age(st: Study) -> float | None:
    if st.patient_age_years is not None:
        return st.patient_age_years
    bd = st.patient.birth_date if st.patient else None
    if bd and st.study_datetime:
        return (st.study_datetime.date() - bd).days / 365.25
    return None


def _stratum(age: float | None) -> str | None:
    if age is None:
        return None
    for label, lo, hi in AGE_STRATA:
        if lo <= age < hi:
            return label
    return None


def _pct(vals: list[float], q: float) -> float | None:
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    qs = statistics.quantiles(sorted(vals), n=100, method="inclusive")
    return qs[int(q) - 1]


def _registry_studies(db: Session, start: date, end: date):
    stmt = (select(Study)
            .options(joinedload(Study.patient), joinedload(Study.device),
                     joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
            .join(ProtocolMapping, Study.protocol_mapping_id == ProtocolMapping.id)
            .join(StandardProtocol, ProtocolMapping.standard_protocol_id == StandardProtocol.id)
            .where(Study.modality == "CT", ProtocolMapping.status.in_(("approved", "auto")),
                   StandardProtocol.registry_group.is_not(None),
                   Study.study_datetime >= datetime.combine(start, datetime.min.time()),
                   Study.study_datetime < datetime.combine(end + timedelta(days=1), datetime.min.time())))
    return db.scalars(stmt).unique().all()


def benchmarks(db: Session, program: str = "leapfrog") -> dict[tuple[str, str], RegistryBenchmark]:
    return {(b.exam, b.age_group): b for b in db.scalars(select(RegistryBenchmark).where(
        RegistryBenchmark.program == program, RegistryBenchmark.metric == "dlp_p75"))}


def leapfrog_report(db: Session, start: date, end: date) -> dict:
    studies = _registry_studies(db, start, end)
    bm = benchmarks(db)
    cells: dict[tuple[str, str], list[Study]] = defaultdict(list)
    excluded = defaultdict(int)
    phantom_issues: dict[tuple[str, str], int] = defaultdict(int)
    for st in studies:
        group = st.standard_protocol.registry_group
        age = _age(st)
        if age is None:
            excluded["age unknown"] += 1
            continue
        stratum = _stratum(age)
        if stratum is None:
            continue  # 18 and over: not part of the pediatric measure
        if st.dlp_total_mgycm is None:
            excluded["no DLP"] += 1
            continue
        expected = "head" if group == "head" else "body"
        if any(e.phantom and e.phantom != expected for e in st.events):
            phantom_issues[(group, stratum)] += 1
        cells[(group, stratum)].append(st)

    rows = []
    for exam, exam_label, _ in EXAMS:
        for label, _, _ in AGE_STRATA:
            ss = cells.get((exam, label), [])
            vals = sorted(s.dlp_total_mgycm for s in ss)
            b = bm.get((exam, label))
            bval = b.value if b else None
            n = len(vals)
            reportable = n >= MIN_N
            p25, p50, p75 = (_pct(vals, 25), _pct(vals, 50), _pct(vals, 75)) if vals else (None, None, None)
            above = sum(1 for v in vals if bval is not None and v > bval)
            rows.append(dict(
                exam=exam, exam_label=exam_label, age_group=label, n=n, reportable=reportable,
                p25=p25, p50=p50, p75=p75, benchmark=bval,
                pct_above=(100.0 * above / n) if (n and bval is not None) else None,
                median_over=(p50 is not None and bval is not None and p50 >= bval),
                phantom_mismatch=phantom_issues.get((exam, label), 0),
                devices=sorted({s.device.label for s in ss}),
            ))
    total = sum(r["n"] for r in rows)
    above_all = sum(round((r["pct_above"] or 0) * r["n"] / 100) for r in rows if r["benchmark"] is not None)
    with_bm = sum(r["n"] for r in rows if r["benchmark"] is not None)
    return dict(start=start, end=end, rows=rows, total=total, excluded=dict(excluded),
                benchmarks_entered=sum(1 for r in rows if r["benchmark"] is not None),
                pct_above_overall=(100.0 * above_all / with_bm) if with_bm else None)


def leapfrog_csv(report: dict) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Leapfrog Hospital Survey 8B: Pediatric CT radiation dose (DLP, mGy*cm)",
                f"{report['start']} to {report['end']}"])
    w.writerow(["exam", "age_stratum", "n_exams", "reportable(n>=10)", "dlp_p25", "dlp_p50", "dlp_p75",
                "benchmark_p75", "pct_exams_above_benchmark", "phantom_mismatch"])
    for r in report["rows"]:
        f = lambda v: "" if v is None else f"{v:.1f}"  # noqa: E731
        w.writerow([r["exam_label"], r["age_group"], r["n"], "yes" if r["reportable"] else "no (fewer than 10)",
                    f(r["p25"]) if r["reportable"] else "", f(r["p50"]) if r["reportable"] else "",
                    f(r["p75"]) if r["reportable"] else "", f(r["benchmark"]), f(r["pct_above"]),
                    r["phantom_mismatch"]])
    return buf.getvalue()


def leapfrog_exams_csv(db: Session, start: date, end: date, salt: str) -> str:
    """Exam-level backing data for the Leapfrog numbers (patient IDs pseudonymised)."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["exam_date", "pseudo_patient", "accession", "device", "standard_protocol", "registry_group",
                "age_years", "age_stratum", "dlp_mgycm", "phantoms"])
    for st in _registry_studies(db, start, end):
        age = _age(st)
        stratum = _stratum(age)
        if stratum is None:
            continue
        w.writerow([f"{st.study_datetime:%Y-%m-%d}", pseudonym(st.patient.patient_id, salt), st.accession_number or "",
                    st.device.label, st.standard_protocol.name, st.standard_protocol.registry_group,
                    f"{age:.2f}", stratum, "" if st.dlp_total_mgycm is None else f"{st.dlp_total_mgycm:.1f}",
                    "/".join(sorted({e.phantom for e in st.events if e.phantom}))])
    return buf.getvalue()


def pseudonym(value: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}|{value}".encode()).hexdigest()[:16]


# ----------------------------------------------------------------------------- ACR DIR-style export

DIR_COLUMNS = [
    "facility", "device_manufacturer", "device_model", "device_serial", "station_name", "exam_date",
    "pseudo_patient", "pseudo_accession", "patient_age_years", "patient_sex", "standard_protocol", "radlex_rpid",
    "study_description", "series_protocol", "acquisition_type", "phantom", "ctdivol_mgy", "dlp_mgycm", "ssde_mgy",
    "wed_cm", "scan_length_mm", "kvp", "exam_dlp_total_mgycm",
]


def dir_export_csv(db: Session, start: date, end: date, salt: str, device_id: int | None = None) -> str:
    """Series-level CT dose export laid out like the ACR Dose Index Registry fields, de-identified.

    The ACR DIR itself receives RDSRs through ACR Connect (or TRIAD) and maps exams with RadLex Playbook IDs.
    This export is for internal benchmarking, spreadsheet work and checking your RPID mapping before
    submission. Patient ID and accession are replaced with salted one-way hashes.
    """
    stmt = (select(Study).options(joinedload(Study.patient), joinedload(Study.device), joinedload(Study.events),
                                  joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
            .where(Study.modality == "CT",
                   Study.study_datetime >= datetime.combine(start, datetime.min.time()),
                   Study.study_datetime < datetime.combine(end + timedelta(days=1), datetime.min.time()))
            .order_by(Study.study_datetime))
    if device_id:
        stmt = stmt.where(Study.device_id == device_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(DIR_COLUMNS)
    for st in db.scalars(stmt).unique():
        if st.protocol_mapping is not None and st.protocol_mapping.status == "ignored":
            continue
        sp = st.standard_protocol
        d: Device = st.device
        base = [d.institution or "", d.manufacturer or "", d.model or "", d.serial_number or "", d.station_name or "",
                f"{st.study_datetime:%Y-%m-%d}", pseudonym(st.patient.patient_id, salt),
                pseudonym(st.accession_number or st.study_instance_uid, salt),
                "" if st.patient_age_years is None else f"{st.patient_age_years:.1f}", st.patient.sex or "",
                sp.name if sp else "", (sp.radlex_rpid or "") if sp else "", st.study_description or ""]
        for e in st.events:
            if e.ctdivol_mgy is None and e.dlp_mgycm is None:
                continue  # localizers without dose
            g = lambda v, p=1: "" if v is None else f"{v:.{p}f}"  # noqa: E731
            w.writerow(base + [e.protocol or "", e.ct_acquisition_type or "", e.phantom or "", g(e.ctdivol_mgy, 2),
                               g(e.dlp_mgycm), g(e.ssde_mgy, 2), g(e.wed_cm), g(e.scanning_length_mm, 0),
                               g(e.kvp, 0), g(st.dlp_total_mgycm)])
    return buf.getvalue()


# ----------------------------------------------------------------------------- facility comparison


def facility_comparison(db: Session, start: date, end: date, adults_only: bool = True) -> list[dict]:
    """Per standard protocol: each facility's (and scanner's) median CTDIvol / DLP / SSDE against its DRL."""
    stmt = (select(Study).options(joinedload(Study.device),
                                  joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
            .where(Study.modality == "CT",
                   Study.study_datetime >= datetime.combine(start, datetime.min.time()),
                   Study.study_datetime < datetime.combine(end + timedelta(days=1), datetime.min.time())))
    if adults_only:
        stmt = stmt.where(Study.patient_age_years >= 18)
    by_sp: dict[int, list[Study]] = defaultdict(list)
    for st in db.scalars(stmt).unique():
        sp = st.standard_protocol
        if sp is not None:
            by_sp[sp.id].append(st)
    out = []
    for _, ss in by_sp.items():
        sp = ss[0].standard_protocol
        fac: dict[str, list[Study]] = defaultdict(list)
        for st in ss:
            fac[st.device.institution or "(facility not reported)"].append(st)
        all_ctdi = [s.ctdivol_max_mgy for s in ss if s.ctdivol_max_mgy is not None]
        overall = _med(all_ctdi)
        rows = []
        for name, fs in sorted(fac.items()):
            devs: dict[str, list[Study]] = defaultdict(list)
            for st in fs:
                devs[st.device.label].append(st)
            rows.append(dict(facility=name, **_stats(fs, sp), devices=[
                dict(device=d, **_stats(v, sp)) for d, v in sorted(devs.items(), key=lambda kv: -len(kv[1]))]))
        out.append(dict(protocol=sp.name, protocol_id=sp.id, n=len(ss), drl_ctdivol=sp.drl_ctdivol_mgy,
                        drl_dlp=sp.drl_dlp_mgycm, drl_source=sp.drl_source, overall_ctdivol_median=overall,
                        facilities=rows))
    out.sort(key=lambda r: -r["n"])
    return out


def _med(vals):
    return statistics.median(vals) if vals else None


def _stats(ss: list[Study], sp: StandardProtocol) -> dict:
    ctdi = [s.ctdivol_max_mgy for s in ss if s.ctdivol_max_mgy is not None]
    dlp = [s.dlp_total_mgycm for s in ss if s.dlp_total_mgycm is not None]
    ssde = [s.ssde_max_mgy for s in ss if s.ssde_max_mgy is not None]
    med_c = _med(ctdi)
    return dict(n=len(ss), ctdivol_median=med_c, ctdivol_p75=_pct(sorted(ctdi), 75) if ctdi else None,
                dlp_median=_med(dlp), ssde_median=_med(ssde),
                ratio_drl=(med_c / sp.drl_ctdivol_mgy) if (med_c and sp.drl_ctdivol_mgy) else None)
