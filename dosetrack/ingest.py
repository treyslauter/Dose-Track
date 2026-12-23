"""Ingest pipeline: DICOM object -> archive -> parse -> patient/device/study/events -> alerts -> notify.

Handles the realities of RDSR feeds:
  * exact duplicates (same SOP Instance UID resent)          -> recorded, ignored
  * several RDSRs for one study (e.g. "continued" or updated -> merged by Irradiation Event UID; the report
    reports sent during and after a procedure)                  covering the most events supplies the totals
  * non-dose SRs or unsupported procedure types              -> recorded as ignored
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pydicom
from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .alerts import evaluate_study
from .config import get_settings
from .db import session_scope
from .dosimetry import ct_event_effective_dose, is_monitoring_series
from . import skindose
from .protocols import assign_protocol
from . import ecqm, organdose
from .ssde import apply_size_overrides, apply_ssde
from . import codealias, plausibility
from .models import Device, IrradiationEvent, Patient, ReceivedObject, ReportCode, ReportTree, Study
from .rdsr.parser import NotADoseReport, ParsedReport, RDSRParseError, parse_dataset

log = logging.getLogger(__name__)

EVENT_FIELDS = [
    "datetime_started", "event_type", "protocol", "target_region", "acquisition_plane", "kvp", "tube_current_ma",
    "exposure_time_s", "dap_gycm2", "rp_dose_gy", "primary_angle_deg", "secondary_angle_deg", "pulse_rate",
    "number_of_pulses", "irradiation_duration_s", "source_detector_mm", "ct_acquisition_type", "ctdivol_mgy",
    "dlp_mgycm", "phantom", "ssde_mgy", "scanning_length_mm", "pitch", "total_collimation_mm",
    "source_isocenter_mm", "source_rp_mm", "table_longitudinal_mm", "table_lateral_mm", "table_height_mm",
    "field_area_cm2", "field_height_mm", "field_width_mm", "wed_cm", "z_top_mm", "z_bottom_mm",
]
PROJ_TOTALS = [
    "plane_count", "dap_total_gycm2", "rp_dose_total_gy", "rp_dose_max_plane_gy", "fluoro_dap_gycm2",
    "fluoro_rp_dose_gy", "acq_dap_gycm2", "acq_rp_dose_gy", "fluoro_time_s", "acq_time_s", "frames_total",
    "reference_point_definition",
]


@dataclass
class IngestResult:
    status: str  # stored | merged | duplicate | ignored | error
    detail: str = ""
    study_id: int | None = None
    new_alert_ids: list[int] | None = None


def _archive(ds: Dataset, rep: ParsedReport | None) -> str | None:
    s = get_settings()
    if not s.keep_raw_objects:
        return None
    sub = rep.study_instance_uid if rep else "unparsed"
    d = s.raw_dir / sub
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{ds.get('SOPInstanceUID', 'unknown')}.dcm"
    try:
        ds.save_as(str(p), enforce_file_format=True)
    except TypeError:  # pydicom < 3
        ds.save_as(str(p), write_like_original=False)
    except Exception:
        log.exception("Could not archive object")
        return None
    return str(p)


def _get_patient(session: Session, rep: ParsedReport) -> Patient:
    p = session.scalar(select(Patient).where(Patient.patient_id == rep.patient_id, Patient.issuer == rep.issuer))
    if p is None:
        p = Patient(patient_id=rep.patient_id, issuer=rep.issuer)
        session.add(p)
    p.name = rep.patient_name or p.name
    p.birth_date = rep.birth_date or p.birth_date
    p.sex = rep.sex or p.sex
    return p


def _get_device(session: Session, rep: ParsedReport) -> Device:
    d = session.scalar(select(Device).where(Device.device_key == rep.device_key))
    if d is None:
        d = Device(device_key=rep.device_key, category=rep.modality)
        session.add(d)
    for attr, val in (("manufacturer", rep.manufacturer), ("model", rep.model), ("serial_number", rep.serial_number),
                      ("station_name", rep.station_name), ("institution", rep.institution),
                      ("department", rep.department)):
        if val and not getattr(d, attr):
            setattr(d, attr, val)
    return d


def _recompute(study: Study) -> None:
    evs = study.events
    study.event_count = len(evs)
    if study.modality == "CT":
        for e in evs:
            if e.is_monitoring is None:
                e.is_monitoring = is_monitoring_series(e.protocol, e.ct_acquisition_type, e.ctdivol_mgy,
                                                       e.total_collimation_mm)
        # bolus-tracking / monitoring series stay in DLP and E but not in the summed or peak CTDIvol
        ct = [e.ctdivol_mgy for e in evs if e.ctdivol_mgy is not None and not e.is_monitoring]
        mon = [e.ctdivol_mgy for e in evs if e.ctdivol_mgy is not None and e.is_monitoring]
        study.ctdivol_sum_mgy = sum(ct) if ct else None
        study.ctdivol_max_mgy = max(ct) if ct else None
        study.monitoring_ctdivol_mgy = round(sum(mon), 2) if mon else None
        dlp_events = [e.dlp_mgycm for e in evs if e.dlp_mgycm is not None]
        if dlp_events:
            ev_sum = sum(dlp_events)
            study.dlp_total_mgycm = max(study.dlp_total_mgycm or 0.0, ev_sum)
        e_vals = [
            ct_event_effective_dose(e.dlp_mgycm, e.target_region, e.protocol, e.phantom, study.patient_age_years)
            for e in evs
        ]
        e_vals = [v for v in e_vals if v is not None]
        study.effective_dose_msv = round(sum(e_vals), 3) if e_vals else None


def ingest_dataset(ds: Dataset, source: str, session: Session | None = None, archive: bool = True) -> IngestResult:
    if session is None:
        with session_scope() as s:
            res = _ingest(ds, source, s)
            alerts = list(res.new_alert_ids or [])
        if alerts:
            _notify(alerts)
        return res
    return _ingest(ds, source, session, archive)


def _notify(alert_ids: list[int]) -> None:
    from .models import Alert
    from .notify import send_alert_notifications

    try:
        with session_scope() as s:
            send_alert_notifications([s.get(Alert, i) for i in alert_ids])
    except Exception:  # pragma: no cover
        log.exception("Notification failure")


def _derive(session: Session, study: Study) -> None:
    """Protocol grouping and derived estimates (skin dose, SSDE, organ dose, CMS1074). Never blocks dose capture."""
    _recompute(study)
    try:
        assign_protocol(session, study)
    except Exception:  # protocol grouping must never block dose capture
        log.exception("Protocol assignment failed for study %s", study.id)
    try:
        if study.modality == "XA":
            skindose.update_study(session, study)
        elif study.modality == "CT":
            apply_ssde(study)
            if study.size_overrides:
                apply_size_overrides(study, study.size_overrides)
                _recompute(study)
            organdose.update_study(study)
            ecqm.update_study(study, session)
    except Exception:  # derived estimates must never block dose capture
        log.exception("Skin dose / SSDE calculation failed for study %s", study.id)


def _example(v) -> str:
    return (f"{v:.6g}" if isinstance(v, float) else str(v))[:64]


def keep_everything(session: Session, study: Study, rep: ParsedReport, sop: str | None, device: Device) -> list[dict]:
    """v0.15: store extra values, the report tree, plausibility issues and the code catalogue. Returns new issues."""
    by_uid = {e.event_uid: e for e in study.events}
    for pe in rep.events:
        ev = by_uid.get(pe.event_uid)
        if ev is not None and pe.extras:
            ev.extras = {**(ev.extras or {}), **pe.extras}
    if rep.extras:
        study.extras = {**(study.extras or {}), **rep.extras}
    issues = plausibility.check_report(rep)
    study.data_issues = plausibility.merge(study.data_issues, issues)
    if rep.tree is not None:
        row = session.scalar(select(ReportTree).where(ReportTree.sop_instance_uid == sop)) if sop else None
        if row is None:
            session.add(ReportTree(study_id=study.id, sop_instance_uid=sop, tree=rep.tree))
        else:
            row.tree, row.study_id = rep.tree, study.id
    if rep.extra_meta:
        mod = study.modality or rep.modality
        examples: dict = dict(rep.extras)
        for pe in rep.events:
            for k, v in pe.extras.items():
                examples.setdefault(k, v)
        rows = {(r.key, r.level): r for r in session.scalars(select(ReportCode).where(
            ReportCode.modality == mod, ReportCode.key.in_(list(rep.extra_meta))))}
        now = datetime.now().replace(microsecond=0)
        for key, m in rep.extra_meta.items():
            r = rows.get((key, m["level"]))
            if r is None:
                r = ReportCode(key=key[:200], modality=mod, level=m["level"], meaning=(m.get("meaning") or "")[:200],
                               unit=(m.get("unit") or None), vt=m.get("vt"), n_reports=0, device_ids=[])
                session.add(r)
                rows[(key, m["level"])] = r
            r.n_reports = (r.n_reports or 0) + 1
            r.last_seen = now
            if device.id and device.id not in (r.device_ids or []):
                r.device_ids = list(r.device_ids or []) + [device.id]
            if key in examples:
                r.example = _example(examples[key])
            if m.get("unit") and not r.unit:
                r.unit = m["unit"][:32]
    return issues


def _ingest(ds: Dataset, source: str, session: Session, archive: bool = True) -> IngestResult:
    _arch = _archive if archive else (lambda *_a: None)
    sop = str(ds.get("SOPInstanceUID", "")) or None
    sop_class = str(ds.get("SOPClassUID", "")) or None

    def record(status, detail="", study_id=None, path=None):
        session.add(ReceivedObject(sop_instance_uid=sop, sop_class_uid=sop_class, source=source[:64],
                                   status=status, detail=detail[:4000] if detail else None, study_id=study_id,
                                   path=path))

    if sop:
        dup = session.scalar(select(ReceivedObject).where(ReceivedObject.sop_instance_uid == sop,
                                                          ReceivedObject.status.in_(("stored", "merged"))))
        if dup is not None:
            record("duplicate", "SOP Instance UID already received", dup.study_id)
            return IngestResult("duplicate", "Already received", dup.study_id)

    try:
        rep = parse_dataset(ds, codealias.current_map(session))
    except NotADoseReport as e:
        record("ignored", str(e))
        return IngestResult("ignored", str(e))
    except RDSRParseError as e:
        record("error", str(e), path=_arch(ds, None))
        return IngestResult("error", str(e))
    except Exception as e:  # defensive: never let one bad object kill the receiver
        log.exception("Unexpected parse failure")
        record("error", f"{type(e).__name__}: {e}", path=_arch(ds, None))
        return IngestResult("error", f"{type(e).__name__}: {e}")

    path = _arch(ds, rep)
    return _store(session, rep, sop, path, record, "rdsr")


FALLBACK_SOURCES = ("images", "ocr")


def _store(session: Session, rep: ParsedReport, sop: str | None, path: str | None, record, dose_source: str,
           replace: bool = False) -> IngestResult:
    """Store one parsed dose record (from a dose report, CT image headers or a dose screen)."""
    patient = _get_patient(session, rep)
    device = _get_device(session, rep)
    session.flush()

    modality = "CT" if rep.kind == "ct" else (device.category if device.category in ("XA", "DX") else rep.modality)

    study = session.scalar(select(Study).where(Study.study_instance_uid == rep.study_instance_uid,
                                               Study.device_id == device.id))
    if study is None:
        # v0.16: a study first recorded from image headers or a dose screen (possibly under a slightly different
        # device key) is taken over when its real dose report arrives
        study = session.scalar(select(Study).where(Study.study_instance_uid == rep.study_instance_uid,
                                                   Study.dose_source.in_(FALLBACK_SOURCES)))
        if study is not None and dose_source == "rdsr":
            study.device = device
    if study is not None and dose_source in FALLBACK_SOURCES and study.dose_source in (None, "rdsr") \
            and study.events:
        record("ignored", "A dose report was already received for this study", study.id)
        return IngestResult("ignored", "Dose report already received", study.id)
    if study is not None and (replace or (study.dose_source in FALLBACK_SOURCES and dose_source == "rdsr")):
        # fallback values are replaced, never mixed with the dose report's
        for ev in list(study.events):
            study.events.remove(ev)
        study.event_count = 0
        for f in PROJ_TOTALS:
            setattr(study, f, None)
        study.dlp_total_mgycm = None
        study.data_issues = None
        study.dose_confirmed_by = study.dose_confirmed_at = None
        session.flush()
    status = "stored"
    if study is None:
        study = Study(patient=patient, device=device, study_instance_uid=rep.study_instance_uid,
                      source_sop_instance_uids=[])
        session.add(study)
        take_totals = True
    else:
        status = "merged"
        take_totals = len(rep.events) >= (study.event_count or 0)
    study.dose_source = None if dose_source == "rdsr" else dose_source

    study.modality = modality
    for attr, val in (("accession_number", rep.accession_number), ("study_description", rep.study_description),
                      ("procedure_name", rep.procedure_name), ("patient_age_years", rep.age_years),
                      ("patient_weight_kg", rep.weight_kg), ("patient_height_m", rep.height_m),
                      ("performing_physician", rep.performing_physician), ("operator", rep.operator),
                      ("referring_physician", rep.referring_physician)):
        if val is not None and (take_totals or getattr(study, attr) is None):
            setattr(study, attr, val)
    if study.study_datetime is None or (rep.study_datetime and rep.study_datetime < study.study_datetime):
        study.study_datetime = rep.study_datetime

    if take_totals:
        if rep.kind == "projection":
            for f in PROJ_TOTALS:
                setattr(study, f, getattr(rep, f))
        else:
            study.dlp_total_mgycm = rep.dlp_total_mgycm

    known = {e.event_uid for e in study.events}
    added = 0
    for pe in rep.events:
        if pe.event_uid in known:
            continue
        ev = IrradiationEvent(event_uid=pe.event_uid, **{f: getattr(pe, f) for f in EVENT_FIELDS})
        if pe.ssde_mgy is not None:
            ev.ssde_source = "rdsr"
        study.events.append(ev)
        known.add(pe.event_uid)
        added += 1
    eds = [pe.wed_cm for pe in rep.events if getattr(pe, "wed_kind", None) == "effective" and pe.wed_cm]
    if eds and study.effective_diameter_source in (None, "rdsr"):
        study.effective_diameter_cm, study.effective_diameter_source = round(max(eds), 1), "rdsr"
    study.source_sop_instance_uids = list(study.source_sop_instance_uids or []) + ([sop] if sop else [])
    session.flush()
    issues = keep_everything(session, study, rep, sop, device)
    _derive(session, study)

    new_alerts = evaluate_study(session, study)
    what = {"rdsr": "report", "images": "dose from CT image headers", "ocr": "dose screen read"}[dose_source]
    detail = f"{rep.kind} {what}, {len(rep.events)} events ({added} new)"
    if rep.warnings:
        detail += "; warnings: " + "; ".join(rep.warnings)
    implaus = [i["msg"] for i in issues if i["kind"] != "unit"]
    if implaus:
        detail += f"; {len(implaus)} implausible value(s): " + "; ".join(implaus[:3])
    if rep.aliases_used:
        detail += "; code aliases used: " + ", ".join(rep.aliases_used)
    record(status, detail, study.id, path)
    session.flush()
    return IngestResult(status, detail, study.id, [a.id for a in new_alerts])


def ingest_report(rep: ParsedReport, source: str, session: Session, dose_source: str, sop: str | None = None,
                  replace: bool = False) -> IngestResult:
    """v0.16: store a dose record built from CT image headers ("images") or a dose screen ("ocr")."""
    def record(status, detail="", study_id=None, path=None):
        session.add(ReceivedObject(sop_instance_uid=sop, sop_class_uid=None, source=source[:64], status=status,
                                   detail=detail[:4000] if detail else None, study_id=study_id, path=path))

    return _store(session, rep, sop, None, record, dose_source, replace=replace)


def ingest_bytes(data: bytes, source: str) -> IngestResult:
    try:
        ds = pydicom.dcmread(BytesIO(data), force=True)
    except Exception as e:
        return IngestResult("error", f"Not a readable DICOM file: {e}")
    return ingest_dataset(ds, source)


def ingest_path(path: str | Path, source: str = "import") -> IngestResult:
    try:
        ds = pydicom.dcmread(str(path), force=True)
    except Exception as e:
        return IngestResult("error", f"Not a readable DICOM file: {e}")
    return ingest_dataset(ds, source)
