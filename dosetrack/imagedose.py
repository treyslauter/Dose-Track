"""Dose from CT image headers (v0.16), for scanners that send no dose report.

Many CT scanners write the CTDIvol of the acquisition into every image header (0018,9345), with kVp, tube current,
pitch, collimation and the slice position. From the first and last image of each series DoseTrack gets:

  * CTDIvol, kVp, mA, exposure, pitch, total collimation, CTDI phantom (when given), kernel, modulation type;
  * the reconstructed z range (ImagePositionPatient), so DLP ≈ CTDIvol × (range + one slice thickness).

Reconstructions of the same acquisition (soft tissue and lung kernels, thin and thick slices) are grouped so they are
counted once: same CTDIvol (±1 %) and kVp, and the same acquisition time (±10 s) or overlapping z ranges within 2
minutes. Localizers, derived images (MPR, MIP, 3D) and secondary captures are skipped.

What this cannot give: the scanner's own DLP (overranging is not visible in images, so helical DLP is usually a few
percent to ~15 % low), fluoroscopy, and anything for scanners that leave CTDIvol out of the header. Every study built
this way is marked "dose from image headers"; when the real dose report arrives it replaces these values.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta

from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ImageSeriesDose, Study
from .rdsr.parser import ParsedEvent, ParsedReport, parse_age, parse_da_tm, parse_date, parse_dt

log = logging.getLogger(__name__)

SKIP_TYPES = {"LOCALIZER", "DERIVED", "SECONDARY", "MPR", "MIP", "MINIP", "REFORMATTED", "PROJECTION IMAGE", "VOLUME",
              "SCREEN SAVE", "3D", "VRT", "CPR", "CURVED"}
QUIET_MINUTES = 5


def _f(v):
    try:
        if v is None or v == "":
            return None
        if isinstance(v, (list, tuple)) or (hasattr(v, "__len__") and not isinstance(v, str)):
            v = list(v)[0]
        return float(v)
    except (TypeError, ValueError, IndexError):
        return None


def _s(ds, kw):
    v = ds.get(kw)
    if v is None:
        return None
    v = str(v).strip()
    return v or None


def _nested(ds: Dataset, kw: str):
    """Value from the dataset, or from Enhanced CT functional groups (shared, then first frame)."""
    v = ds.get(kw)
    if v not in (None, ""):
        return v
    for grp in ("SharedFunctionalGroupsSequence", "PerFrameFunctionalGroupsSequence"):
        for item in (ds.get(grp) or [])[:1]:
            for sub in ("CTExposureSequence", "CTXRayDetailsSequence", "CTAcquisitionDetailsSequence",
                        "CTGeometrySequence", "CTReconstructionSequence", "CTTableDynamicsSequence",
                        "PlanePositionSequence", "PixelMeasuresSequence", "CTAcquisitionTypeSequence"):
                for it in (item.get(sub) or [])[:1]:
                    v = it.get(kw)
                    if v not in (None, ""):
                        return v
    return None


def image_types(ds: Dataset) -> set[str]:
    it = ds.get("ImageType") or []
    vals = [str(x).upper() for x in (it if isinstance(it, (list, tuple)) or hasattr(it, "__iter__") and not isinstance(it, str) else [it])]
    out = set(vals)
    for item in (ds.get("SharedFunctionalGroupsSequence") or [])[:1]:
        for fr in (item.get("CTImageFrameTypeSequence") or [])[:1]:
            out |= {str(x).upper() for x in (fr.get("FrameType") or [])}
    return out


def usable(ds: Dataset) -> tuple[bool, str]:
    t = image_types(ds)
    bad = t & SKIP_TYPES
    if bad:
        return False, f"image type {'/'.join(sorted(bad))}"
    desc = (_s(ds, "SeriesDescription") or "").lower()
    if any(k in desc for k in ("topogram", "scout", "surview", "localizer", "scanogram", "dose report", "patient protocol",
                               "mpr", "mip", "3d", "vrt")):
        return False, "localizer or derived series (description)"
    return True, ""


def header_values(ds: Dataset) -> dict:
    """Dose-related values of one CT image header (no pixels)."""
    pos = _nested(ds, "ImagePositionPatient")
    z = _f(list(pos)[2]) if pos is not None and len(list(pos)) >= 3 else _f(ds.get("SliceLocation"))
    ph = None
    seq = _nested(ds, "CTDIPhantomTypeCodeSequence")
    if seq:
        code = str(seq[0].get("CodeValue", ""))
        mean = str(seq[0].get("CodeMeaning", "")).lower()
        ph = "head" if code == "113690" or "head" in mean or "16" in mean else (
            "body" if code == "113691" or "body" in mean or "32" in mean else None)
    return {
        "ctdivol": _f(_nested(ds, "CTDIvol")),
        "kvp": _f(_nested(ds, "KVP")),
        "ma": _f(_nested(ds, "XRayTubeCurrentInmA")) or _f(_nested(ds, "XRayTubeCurrent")),
        "mas": _f(_nested(ds, "ExposureInmAs")) or _f(_nested(ds, "Exposure")),
        "exposure_time_ms": _f(_nested(ds, "ExposureTimeInms")) or _f(_nested(ds, "ExposureTime")),
        "pitch": _f(_nested(ds, "SpiralPitchFactor")),
        "total_collimation_mm": _f(_nested(ds, "TotalCollimationWidth")),
        "single_collimation_mm": _f(_nested(ds, "SingleCollimationWidth")),
        "slice_mm": _f(_nested(ds, "SliceThickness")),
        "kernel": _s(ds, "ConvolutionKernel") or (str(_nested(ds, "ConvolutionKernel")) if _nested(ds, "ConvolutionKernel") else None),
        "modulation": _s(ds, "ExposureModulationType") or (str(_nested(ds, "ExposureModulationType")) if _nested(ds, "ExposureModulationType") else None),
        "dcd_mm": _f(_nested(ds, "DataCollectionDiameter")),
        "phantom": ph,
        "z": z,
        "acq_number": _s(ds, "AcquisitionNumber"),
        "acq_dt": (_s(ds, "AcquisitionDateTime") or ((_s(ds, "AcquisitionDate") or _s(ds, "StudyDate") or "") +
                                                     (_s(ds, "AcquisitionTime") or ""))) or None,
        "series_number": _s(ds, "SeriesNumber"),
        "series_desc": _s(ds, "SeriesDescription"),
        "protocol": _s(ds, "ProtocolName"),
        "body_part": _s(ds, "BodyPartExamined"),
        "frame_of_ref": _s(ds, "FrameOfReferenceUID"),
    }


HEADER_KW = ["PatientID", "IssuerOfPatientID", "PatientName", "PatientBirthDate", "PatientSex", "PatientAge",
             "PatientWeight", "PatientSize", "StudyInstanceUID", "AccessionNumber", "StudyDate", "StudyTime",
             "StudyDescription", "PerformingPhysicianName", "OperatorsName", "ReferringPhysicianName", "Manufacturer",
             "ManufacturerModelName", "DeviceSerialNumber", "StationName", "InstitutionName",
             "InstitutionalDepartmentName", "DeviceUID", "SoftwareVersions"]


def study_header(ds: Dataset) -> dict:
    out = {}
    for kw in HEADER_KW:
        v = ds.get(kw)
        if v not in (None, ""):
            out[kw] = str(v) if not isinstance(v, (int, float)) else v
    return out


def add_image(db: Session, ds: Dataset) -> tuple[str, str]:
    """Record one CT image's dose header in its series row. Returns (status, detail)."""
    study_uid = _s(ds, "StudyInstanceUID")
    series_uid = _s(ds, "SeriesInstanceUID")
    if not study_uid or not series_uid:
        return "ignored", "no study or series UID"
    ok, why = usable(ds)
    row = db.scalar(select(ImageSeriesDose).where(ImageSeriesDose.series_uid == series_uid))
    if row is None:
        row = ImageSeriesDose(study_uid=study_uid, series_uid=series_uid, n_images=0, values={})
        db.add(row)
    v = header_values(ds)
    vals = dict(row.values or {})
    if not ok:
        vals["skip"] = why
    vals.setdefault("header", study_header(ds))
    for k in ("kvp", "ma", "pitch", "total_collimation_mm", "single_collimation_mm", "slice_mm", "kernel", "modulation",
              "dcd_mm", "phantom", "acq_number", "series_number", "series_desc", "protocol", "body_part",
              "frame_of_ref", "exposure_time_ms"):
        if v.get(k) is not None and vals.get(k) is None:
            vals[k] = v[k]
    if v["ctdivol"] is not None:
        vals["ctdivol"] = sorted(set((vals.get("ctdivol") or []) + [round(v["ctdivol"], 4)]))[:20]
    if v["mas"] is not None:
        vals["mas"] = (vals.get("mas") or []) + [v["mas"]]
        vals["mas"] = vals["mas"][-50:]
    if v["acq_dt"]:
        vals["acq_dt"] = min(vals.get("acq_dt") or v["acq_dt"], v["acq_dt"])
    if v["z"] is not None:
        row.z_min = v["z"] if row.z_min is None else min(row.z_min, v["z"])
        row.z_max = v["z"] if row.z_max is None else max(row.z_max, v["z"])
    row.n_images = (row.n_images or 0) + 1
    row.values = vals
    row.status = "collecting"
    row.updated_at = datetime.now()
    return ("stored", f"series {v.get('series_number') or ''} CTDIvol {v['ctdivol']}") if ok else ("ignored", why)


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return parse_dt(s) or parse_da_tm(s[:8], s[8:]) if len(s) >= 8 else None


def group_series(rows: list[ImageSeriesDose]) -> list[list[ImageSeriesDose]]:
    """Group reconstructions of the same acquisition (see module docstring)."""
    cands = [r for r in rows if not (r.values or {}).get("skip") and (r.values or {}).get("ctdivol")]
    cands.sort(key=lambda r: ((r.values.get("acq_dt") or ""), r.z_min or 0))
    groups: list[list[ImageSeriesDose]] = []
    for r in cands:
        c = statistics.median(r.values["ctdivol"])
        t = _dt(r.values.get("acq_dt"))
        placed = False
        for g in groups:
            g0 = g[0]
            c0 = statistics.median(g0.values["ctdivol"])
            if abs(c - c0) > 0.01 * max(c, c0, 1e-6):
                continue
            if (r.values.get("kvp") or 0) != (g0.values.get("kvp") or 0):
                continue
            t0 = _dt(g0.values.get("acq_dt"))
            same_time = t and t0 and abs((t - t0).total_seconds()) <= 10
            same_acq = (r.values.get("acq_number") and r.values.get("acq_number") == g0.values.get("acq_number")
                        and r.values.get("frame_of_ref") == g0.values.get("frame_of_ref"))
            overlap = False
            if None not in (r.z_min, r.z_max, g0.z_min, g0.z_max):
                lo, hi = max(r.z_min, g0.z_min), min(r.z_max, g0.z_max)
                span = min(r.z_max - r.z_min, g0.z_max - g0.z_min)
                overlap = hi - lo >= 0.8 * span if span > 0 else abs(r.z_min - g0.z_min) < 1
            near = t and t0 and abs((t - t0).total_seconds()) <= 120
            if same_time or (overlap and (near or same_acq or not (t and t0))):
                g.append(r)
                placed = True
                break
        if not placed:
            groups.append([r])
    return groups


def build_report(rows: list[ImageSeriesDose]) -> ParsedReport | None:
    groups = group_series(rows)
    if not groups:
        return None
    head = next((r.values.get("header") for r in rows if (r.values or {}).get("header")), {}) or {}
    events = []
    for g in groups:
        ctdi = statistics.median(g[0].values["ctdivol"])
        zs = [r.z_min for r in g if r.z_min is not None] + [r.z_max for r in g if r.z_max is not None]
        thick = max([r.values.get("slice_mm") or 0 for r in g] or [0])
        length = (max(zs) - min(zs) + thick) if zs else None
        lead = max(g, key=lambda r: r.n_images)
        v = lead.values
        pitch = v.get("pitch")
        phantom, assumed = v.get("phantom"), False
        if not phantom:
            # Not in the header: the usual convention (16 cm for head scans, 32 cm for body). Paediatric body scans
            # on some scanners use 16 cm, so the assumption is recorded and shown.
            txt = " ".join([str(v.get(k) or "") for k in ("body_part", "series_desc", "protocol")]
                           + [str((v.get("header") or {}).get("StudyDescription") or "")]).lower()
            phantom = "head" if any(w in txt for w in ("head", "brain", "skull", "sinus", "orbit")) else "body"
            assumed = True
        acq_type = "Spiral Acquisition" if pitch else ("Sequenced Acquisition" if length and length > (thick or 0) + 1
                                                       else "Stationary Acquisition")
        ev = ParsedEvent(
            event_uid=f"img:{lead.series_uid}"[:64],
            datetime_started=_dt(v.get("acq_dt")),
            event_type=acq_type, ct_acquisition_type=acq_type,
            protocol=v.get("series_desc") or v.get("protocol"),
            target_region=v.get("body_part"),
            kvp=v.get("kvp"), tube_current_ma=v.get("ma"),
            exposure_time_s=(v["exposure_time_ms"] / 1000) if v.get("exposure_time_ms") else None,
            ctdivol_mgy=round(ctdi, 3),
            dlp_mgycm=round(ctdi * length / 10, 2) if length else None,
            phantom=phantom,
            scanning_length_mm=round(length, 1) if length else None,
            pitch=pitch, total_collimation_mm=v.get("total_collimation_mm"),
            z_top_mm=max(zs) if zs else None, z_bottom_mm=min(zs) if zs else None,
        )
        ev.extras = {k: val for k, val in (("IMG:series_grouped", float(len(g))),
                                           ("IMG:phantom_assumed", f"{phantom} (not in header)" if assumed else None),
                                           ("IMG:kernel", v.get("kernel")),
                                           ("IMG:modulation", v.get("modulation")),
                                           ("IMG:data_collection_diameter_mm", v.get("dcd_mm")),
                                           ("IMG:single_collimation_mm", v.get("single_collimation_mm")))
                     if val is not None}
        events.append(ev)
    events.sort(key=lambda e: e.datetime_started or datetime.min)
    bd = parse_date(head.get("PatientBirthDate"))
    sdt = parse_da_tm(head.get("StudyDate"), head.get("StudyTime")) or min(
        (e.datetime_started for e in events if e.datetime_started), default=None) or datetime.now().replace(microsecond=0)
    age = parse_age(head.get("PatientAge"))
    if age is None and bd:
        age = round((sdt.date() - bd).days / 365.25, 2)
    dev_uid = head.get("DeviceUID")
    key = dev_uid or "|".join(str(head.get(k) or "") for k in ("Manufacturer", "ManufacturerModelName",
                                                              "DeviceSerialNumber", "StationName"))

    def fnum(k):
        try:
            return float(head[k]) if head.get(k) not in (None, "") else None
        except (TypeError, ValueError):
            return None

    rep = ParsedReport(
        sop_instance_uid="", sop_class_uid="", kind="ct", modality="CT",
        patient_id=head.get("PatientID") or "UNKNOWN", issuer=head.get("IssuerOfPatientID") or "",
        patient_name=head.get("PatientName"), birth_date=bd, sex=head.get("PatientSex"), age_years=age,
        weight_kg=fnum("PatientWeight"), height_m=fnum("PatientSize"),
        study_instance_uid=rows[0].study_uid, accession_number=head.get("AccessionNumber"), study_datetime=sdt,
        study_description=head.get("StudyDescription"), procedure_name=head.get("StudyDescription"),
        performing_physician=head.get("PerformingPhysicianName"), operator=head.get("OperatorsName"),
        referring_physician=head.get("ReferringPhysicianName"), device_key=key,
        manufacturer=head.get("Manufacturer"), model=head.get("ManufacturerModelName"),
        serial_number=head.get("DeviceSerialNumber"), station_name=head.get("StationName"),
        institution=head.get("InstitutionName"), department=head.get("InstitutionalDepartmentName"),
        events=events,
        warnings=["Dose from CT image headers: no dose report received; DLP estimated as CTDIvol × reconstructed "
                  "range (overranging not included)"],
    )
    rep.dlp_total_mgycm = round(sum(e.dlp_mgycm or 0 for e in events), 2) or None
    rep.reported_event_count = len(events)
    skipped = [r for r in rows if (r.values or {}).get("skip")]
    no_ctdi = [r for r in rows if not (r.values or {}).get("skip") and not (r.values or {}).get("ctdivol")]
    rep.extras = {"IMG:series_total": float(len(rows)), "IMG:series_skipped": float(len(skipped)),
                  "IMG:series_without_ctdivol": float(len(no_ctdi))}
    if head.get("SoftwareVersions"):
        rep.extras["IMG:software"] = str(head["SoftwareVersions"])[:64]
    rep.extra_meta = {k: {"meaning": {"IMG:series_grouped": "Series grouped as one acquisition",
                                      "IMG:phantom_assumed": "CTDI phantom assumed",
                                      "IMG:kernel": "Reconstruction kernel", "IMG:modulation": "Exposure modulation type",
                                      "IMG:data_collection_diameter_mm": "Data collection diameter",
                                      "IMG:single_collimation_mm": "Single collimation width",
                                      "IMG:series_total": "Series seen", "IMG:series_skipped": "Series skipped (derived/localizer)",
                                      "IMG:series_without_ctdivol": "Series without CTDIvol in header",
                                      "IMG:software": "Scanner software version"}.get(k, k),
                          "unit": "mm" if k.endswith("_mm") else None,
                          "vt": "TEXT" if k in ("IMG:kernel", "IMG:modulation", "IMG:software", "IMG:phantom_assumed") else "NUM",
                          "level": "study" if k in rep.extras else "event"}
                      for k in set(rep.extras) | {k for e in events for k in e.extras}}
    if no_ctdi and not events:
        rep.warnings.append("No CTDIvol in these image headers")
    return rep


def finalize(db: Session, study_uid: str, source: str = "images") -> str:
    """Build (or rebuild) the study's dose record from its collected series."""
    from .ingest import ingest_report

    rows = [r for r in db.scalars(select(ImageSeriesDose).where(ImageSeriesDose.study_uid == study_uid))
            if not r.series_uid.startswith("tried:")]
    if not rows:
        return "no image headers collected"
    existing = db.scalars(select(Study).where(Study.study_instance_uid == study_uid)).all()
    if any(st.dose_source in (None, "rdsr") and st.events for st in existing):
        for r in rows:
            r.status = "skipped"
        return "dose report already received; image headers not used"
    if any(st.dose_source == "ocr" and st.dose_confirmed_at for st in existing):
        return "confirmed dose screen values kept"
    rep = build_report(rows)
    if rep is None:
        for r in rows:
            r.status = "skipped"
        return "no usable series with CTDIvol in the header"
    res = ingest_report(rep, source, db, "images", sop=f"img:{study_uid}"[:64], replace=True)
    for r in rows:
        r.status = "used"
    return f"{res.status}: {res.detail}"


def finalize_due(db: Session, quiet_minutes: int = QUIET_MINUTES) -> int:
    """Finish studies whose series have been quiet for a few minutes (images pushed to the receiver)."""
    cut = datetime.now() - timedelta(minutes=quiet_minutes)
    uids = {r.study_uid for r in db.scalars(select(ImageSeriesDose).where(ImageSeriesDose.status == "collecting"))}
    n = 0
    for uid in uids:
        rows = db.scalars(select(ImageSeriesDose).where(ImageSeriesDose.study_uid == uid)).all()
        if all(r.updated_at <= cut for r in rows):
            try:
                finalize(db, uid)
                n += 1
            except Exception:  # noqa: BLE001
                log.exception("Image-header dose failed for %s", uid)
                for r in rows:
                    r.status = "skipped"
    return n
