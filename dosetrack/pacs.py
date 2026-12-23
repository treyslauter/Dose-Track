"""PACS query/retrieve: find dose reports (RDSRs) in PACS and pull any DoseTrack hasn't received.

The primary feed is a PACS auto-route rule that forwards RDSRs to DoseTrack's receiver as they arrive.
This module is the safety net and the back-loader: it asks PACS (C-FIND) for CT and fluoroscopy studies in a
date range, finds their SR series, skips objects already received, and retrieves the rest with C-MOVE (PACS
sends them to our receiver) or C-GET (pulled over the same connection).
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from pydicom.dataset import Dataset
from pynetdicom import AE, build_role, evt
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelMove,
)
from sqlalchemy import select

from .config import get_settings
from .db import session_scope
from .ingest import ingest_dataset
from .models import PacsQuery, ReceivedObject
from .rdsr.codes import RDSR_SOP_CLASSES

log = logging.getLogger(__name__)
_run_lock = threading.Lock()


class PacsError(Exception):
    pass


@dataclass
class QueryResult:
    studies: int = 0
    found: int = 0
    already_have: int = 0
    retrieved: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)
    no_report: int = 0  # v0.16: studies with no dose report in PACS
    fallback: dict = field(default_factory=dict)


def _associate(ae: AE, ext_neg=None, evt_handlers=None):
    s = get_settings()
    kwargs = {"ae_title": s.pacs_ae_title, "ext_neg": ext_neg, "evt_handlers": evt_handlers}
    if s.pacs_tls:
        from .tls import client_context

        kwargs["tls_args"] = (client_context(), s.pacs_host)
    assoc = ae.associate(s.pacs_host, s.pacs_port, **{k: v for k, v in kwargs.items() if v is not None})
    if not assoc.is_established:
        raise PacsError(f"Could not connect to PACS {s.pacs_ae_title}@{s.pacs_host}:{s.pacs_port}")
    return assoc


def _new_ae() -> AE:
    s = get_settings()
    ae = AE(ae_title=s.scp_ae_title)
    ae.acse_timeout = ae.dimse_timeout = ae.network_timeout = s.pacs_timeout_s
    return ae


def _find(assoc, query: Dataset) -> list[Dataset]:
    out = []
    for status, ident in assoc.send_c_find(query, StudyRootQueryRetrieveInformationModelFind):
        if status is None:
            raise PacsError("PACS did not answer the query (timeout or connection lost)")
        if status.Status in (0xFF00, 0xFF01) and ident is not None:
            out.append(ident)
        elif status.Status not in (0x0000, 0xFF00, 0xFF01):
            raise PacsError(f"C-FIND failed with status 0x{status.Status:04X}")
    return out


def find_dose_objects(day_from: date, day_to: date, modalities: list[str],
                      no_report: dict | None = None) -> tuple[int, list[tuple[str, str, str]]]:
    """Return (number of studies, [(study_uid, series_uid, sop_uid), ...]) for RDSR candidates in the date range.
    v0.16: studies with no SR series are added to `no_report` (uid -> study date/time) for the fallbacks."""
    ae = _new_ae()
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    assoc = _associate(ae)
    try:
        studies: dict[str, datetime | None] = {}
        day = day_from
        while day <= day_to:  # one day at a time keeps under PACS result-count limits
            for mod in modalities:
                q = Dataset()
                q.QueryRetrieveLevel = "STUDY"
                q.StudyDate = day.strftime("%Y%m%d")
                q.ModalitiesInStudy = mod
                q.StudyInstanceUID = ""
                q.StudyTime = ""
                for r in _find(assoc, q):
                    uid = str(r.get("StudyInstanceUID", "")).strip()
                    if uid:
                        tm = str(r.get("StudyTime", "") or "").split(".")[0].ljust(6, "0")[:6]
                        try:
                            studies[uid] = datetime.strptime(day.strftime("%Y%m%d") + tm, "%Y%m%d%H%M%S")
                        except ValueError:
                            studies[uid] = datetime.combine(day, datetime.min.time())
            day += timedelta(days=1)

        objects: list[tuple[str, str, str]] = []
        for study_uid in studies:
            q = Dataset()
            q.QueryRetrieveLevel = "SERIES"
            q.StudyInstanceUID = study_uid
            q.Modality = "SR"
            q.SeriesInstanceUID = ""
            n_before = len(objects)
            for series in _find(assoc, q):
                series_uid = str(series.get("SeriesInstanceUID", "")).strip()
                if not series_uid:
                    continue
                qi = Dataset()
                qi.QueryRetrieveLevel = "IMAGE"
                qi.StudyInstanceUID = study_uid
                qi.SeriesInstanceUID = series_uid
                qi.SOPInstanceUID = ""
                qi.SOPClassUID = ""
                for inst in _find(assoc, qi):
                    sop = str(inst.get("SOPInstanceUID", "")).strip()
                    cls = str(inst.get("SOPClassUID", "")).strip()
                    # Some PACS don't return SOP Class at image level; keep those and let ingest decide
                    if sop and (not cls or cls in RDSR_SOP_CLASSES):
                        objects.append((study_uid, series_uid, sop))
            if len(objects) == n_before and no_report is not None:
                no_report[study_uid] = studies[study_uid]  # SR series, if any, hold no dose report
        return len(studies), objects
    finally:
        assoc.release()


def _retrieve(objects: list[tuple[str, str, str]], res: QueryResult) -> None:
    s = get_settings()
    if not objects:
        return
    mode = s.pacs_retrieve.lower()
    ae = _new_ae()
    handlers, ext_neg = None, None
    if mode == "get":
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
        ext_neg = []
        for uid in RDSR_SOP_CLASSES:
            ae.add_requested_context(uid)
            ext_neg.append(build_role(uid, scp_role=True))

        def on_store(event):
            ds = event.dataset
            ds.file_meta = event.file_meta
            try:
                ingest_dataset(ds, f"pacs-get:{s.pacs_ae_title}")
            except Exception:
                log.exception("Ingest of retrieved object failed")
            return 0x0000

        handlers = [(evt.EVT_C_STORE, on_store)]
    else:
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)

    assoc = _associate(ae, ext_neg=ext_neg, evt_handlers=handlers)
    try:
        for study_uid, series_uid, sop in objects:
            q = Dataset()
            q.QueryRetrieveLevel = "IMAGE"
            q.StudyInstanceUID, q.SeriesInstanceUID, q.SOPInstanceUID = study_uid, series_uid, sop
            if mode == "get":
                responses = assoc.send_c_get(q, StudyRootQueryRetrieveInformationModelGet)
            else:
                responses = assoc.send_c_move(q, s.scp_ae_title, StudyRootQueryRetrieveInformationModelMove)
            final = None
            for status, _ in responses:
                if status is None:
                    break
                final = status
            if final is not None and final.Status in (0x0000, 0xB000):
                res.retrieved += 1
            else:
                res.failed += 1
                code = f"0x{final.Status:04X}" if final is not None else "no response"
                res.errors.append(f"Retrieve of {sop} failed ({code})")
    finally:
        assoc.release()


# ----------------------------------------------------------------------------- CT images for SSDE

_NON_AXIAL = ("scout", "topo", "locali", "surview", "scanogram", "dose", "report", "screen", "mip", "3d", "vr ",
              "cor", "sag", "lung window")


def _axial_series(assoc, study_uid: str) -> list[tuple[int, str, str]]:
    """Diagnostic axial CT series of a study as (instances, series UID, description), largest first."""
    q = Dataset()
    q.QueryRetrieveLevel = "SERIES"
    q.StudyInstanceUID = study_uid
    q.Modality = "CT"
    q.SeriesInstanceUID = ""
    q.SeriesDescription = ""
    q.NumberOfSeriesRelatedInstances = ""
    candidates = []
    for ser in _find(assoc, q):
        desc = str(ser.get("SeriesDescription", "") or "")
        if any(k in desc.lower() for k in _NON_AXIAL):
            continue
        try:
            n = int(ser.get("NumberOfSeriesRelatedInstances", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        uid = str(ser.get("SeriesInstanceUID", "")).strip()
        if uid:
            candidates.append((n, uid, desc))
    candidates.sort(reverse=True)
    return candidates


def _series_instances(assoc, study_uid: str, series_uid: str) -> list[str]:
    qi = Dataset()
    qi.QueryRetrieveLevel = "IMAGE"
    qi.StudyInstanceUID = study_uid
    qi.SeriesInstanceUID = series_uid
    qi.SOPInstanceUID = ""
    qi.InstanceNumber = ""
    insts = []
    for inst in _find(assoc, qi):
        try:
            num = int(inst.get("InstanceNumber", 0) or 0)
        except (TypeError, ValueError):
            num = 0
        sop = str(inst.get("SOPInstanceUID", "")).strip()
        if sop:
            insts.append((num, sop))
    insts.sort()
    return [sop for _, sop in insts]


def _spread(items: list, k: int) -> list:
    """k items evenly spread through the list, middle first (so a 1-image sample is the middle slice)."""
    if not items or k <= 0:
        return []
    if k == 1 or len(items) == 1:
        return [items[len(items) // 2]]
    k = min(k, len(items))
    idx = sorted({round(i * (len(items) - 1) / (k + 1)) for i in range(1, k + 1)} | {len(items) // 2})
    idx.sort(key=lambda i: abs(i - len(items) // 2))
    return [items[i] for i in idx[:k]]


def _pick_axial_slice(assoc, study_uid: str) -> tuple[str, str] | None:
    picked = _pick_images(assoc, study_uid, per_series=1, max_series=1, anatomy=False)
    return picked[0] if picked else None


def _localizer_images(assoc, study_uid: str, limit: int = 2) -> list[tuple[str, str]]:
    """The localizer (scout / topogram / surview) images of a study: first image of up to `limit` series."""
    q = Dataset()
    q.QueryRetrieveLevel = "SERIES"
    q.StudyInstanceUID = study_uid
    q.Modality = "CT"
    q.SeriesInstanceUID = ""
    q.SeriesDescription = ""
    out = []
    for ser in _find(assoc, q):
        desc = str(ser.get("SeriesDescription", "") or "").lower()
        if not any(k in desc for k in ("scout", "topo", "surview", "locali", "scanogram")):
            continue
        uid = str(ser.get("SeriesInstanceUID", "")).strip()
        insts = _series_instances(assoc, study_uid, uid) if uid else []
        out.extend((uid, sop) for sop in insts[:2])
        if len(out) >= limit:
            break
    return out[:limit]


# SOP instances retrieved only for scan position and centring (first / last slice of a series): size and noise
# are not measured on them (partial anatomy at the ends). Shared with the in-process DICOM receiver.
ANATOMY_ONLY: set[str] = set()


def _pick_images(assoc, study_uid: str, per_series: int, max_series: int,
                 anatomy: bool = True) -> list[tuple[str, str]]:
    out = []
    for i, (_, series_uid, _desc) in enumerate(_axial_series(assoc, study_uid)[:max_series]):
        insts = _series_instances(assoc, study_uid, series_uid)
        picked = _spread(insts, per_series)
        if anatomy and i == 0 and len(insts) > 2:
            # first and last slice give the reconstructed z range of the main series (scan range fallback)
            ends = [sop for sop in (insts[0], insts[-1]) if sop not in picked]
            ANATOMY_ONLY.update(ends)
            picked += ends
        out.extend((series_uid, sop) for sop in picked)
    if anatomy:
        out = _localizer_images(assoc, study_uid) + out
    return out


def fetch_ct_images(study_uid: str, per_series: int | None = None, max_series: int | None = None,
                    anatomy: bool = True) -> str:
    """Retrieve a sample of slices from the main axial CT series of a study and measure patient size (WED,
    effective diameter) and global image noise on each. C-GET handles the images in-process. With C-MOVE they
    arrive at the DICOM receiver, which must have DOSETRACK_WED_FROM_IMAGES=true. Slices are never stored; a reduced picture of the localizer is (see anatomy.py)."""
    from .ssde import CT_IMAGE_CLASSES, ingest_ct_image

    s = get_settings()
    per_series = per_series or s.iq_images_per_series
    max_series = max_series or s.iq_max_series
    ae = _new_ae()
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    assoc = _associate(ae)
    try:
        picked = _pick_images(assoc, study_uid, per_series, max_series, anatomy=anatomy)
    finally:
        assoc.release()
    if not picked:
        return "no axial CT series found in PACS"
    mode = s.pacs_retrieve.lower()
    outcome = {"msg": "retrieve requested", "n": 0}
    ae = _new_ae()
    handlers, ext_neg = None, None
    if mode == "get":
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
        ext_neg = []
        for uid in CT_IMAGE_CLASSES:
            ae.add_requested_context(uid)
            ext_neg.append(build_role(uid, scp_role=True))

        def on_store(event):
            ds = event.dataset
            ds.file_meta = event.file_meta
            try:
                with session_scope() as db:
                    status, detail = ingest_ct_image(db, ds, "pacs-get")
                outcome["msg"] = detail
                outcome["n"] += 1
            except Exception as e:
                log.exception("CT image measurement failed")
                outcome["msg"] = f"CT image measurement failed: {e}"
            return 0x0000

        handlers = [(evt.EVT_C_STORE, on_store)]
    else:
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelMove)
    assoc = _associate(ae, ext_neg=ext_neg, evt_handlers=handlers)
    try:
        for series_uid, sop in picked:
            q = Dataset()
            q.QueryRetrieveLevel = "IMAGE"
            q.StudyInstanceUID, q.SeriesInstanceUID, q.SOPInstanceUID = study_uid, series_uid, sop
            if mode == "get":
                responses = assoc.send_c_get(q, StudyRootQueryRetrieveInformationModelGet)
            else:
                responses = assoc.send_c_move(q, s.scp_ae_title, StudyRootQueryRetrieveInformationModelMove)
            for status, _ in responses:
                if status is None:
                    return "PACS did not answer the retrieve"
    finally:
        assoc.release()
    if mode == "get":
        return f"{outcome['n']} of {len(picked)} images measured. Last: {outcome['msg']}"
    return f"{len(picked)} images requested by C-MOVE"


def fetch_wed_image(study_uid: str) -> str:
    """Retrieve the middle slice of the main axial series (size only, one image)."""
    return fetch_ct_images(study_uid, per_series=1, max_series=1, anatomy=False)


def fetch_missing_wed(days: int = 7, limit: int = 200) -> dict:
    """Fetch sample CT slices for recent CT studies with no patient size, image noise or localizer yet."""
    from .models import Study

    since = datetime.now() - timedelta(days=days)
    with session_scope() as db:
        uids = list(dict.fromkeys(db.scalars(
            select(Study.study_instance_uid).where(Study.modality == "CT",
                                                   (Study.wed_cm.is_(None) | Study.global_noise_hu.is_(None)
                                                    | Study.localizer.is_(None)),
                                                   Study.study_datetime >= since)
            .order_by(Study.study_datetime.desc()).limit(limit))))
    done, failed = 0, 0
    for uid in uids:
        try:
            fetch_ct_images(uid)
            done += 1
        except Exception:
            log.exception("WED fetch failed for %s", uid)
            failed += 1
    return {"studies": len(uids), "requested": done, "failed": failed}


def run_query(day_from: date, day_to: date, trigger: str) -> QueryResult:
    """Query PACS for the date range and retrieve RDSRs not yet received. Safe to call repeatedly."""
    s = get_settings()
    if not (s.pacs_ae_title and s.pacs_host):
        raise PacsError("PACS is not configured (DOSETRACK_PACS_AE_TITLE / _HOST)")
    if not _run_lock.acquire(blocking=False):
        raise PacsError("A PACS query is already running")
    res = QueryResult()
    with session_scope() as db:
        run = PacsQuery(trigger=trigger[:32], date_from=day_from, date_to=day_to)
        db.add(run)
        db.flush()
        run_id = run.id
    try:
        modalities = [m.strip() for m in s.pacs_modalities.split(",") if m.strip()]
        no_report: dict = {}
        res.studies, objects = find_dose_objects(day_from, day_to, modalities, no_report)
        res.no_report = len(no_report)
        res.found = len(objects)
        with session_scope() as db:
            have = set(db.scalars(select(ReceivedObject.sop_instance_uid).where(
                ReceivedObject.sop_instance_uid.in_([o[2] for o in objects]))).all()) if objects else set()
        todo = [o for o in objects if o[2] not in have]
        res.already_have = len(objects) - len(todo)
        _retrieve(todo, res)
        if no_report and (s.image_dose_fallback or s.dose_screens):
            from .fallback import fetch_missing

            # dose reports just retrieved count too: only exams still without one get the fallbacks
            res.fallback = fetch_missing(no_report)
        status, detail = ("ok" if not res.failed else "error"), None
    except Exception as e:
        log.exception("PACS query failed")
        res.errors.append(str(e))
        status = "error"
    finally:
        _run_lock.release()
    with session_scope() as db:
        run = db.get(PacsQuery, run_id)
        run.finished_at = datetime.now().replace(microsecond=0)
        run.studies_found, run.objects_found, run.objects_retrieved = res.studies, res.found, res.retrieved
        run.status = status
        detail = f"{res.already_have} already received; {res.failed} failed"
        if res.no_report:
            detail += (f"; {res.no_report} without a dose report"
                       f" ({res.fallback.get('done', 0)} read from image headers or dose screens)")
        if res.errors:
            detail += "; " + "; ".join(res.errors[:10])
        run.detail = detail
    log.info("PACS query %s..%s: %d studies, %d dose objects, %d new retrieved, %d failed",
             day_from, day_to, res.studies, res.found, res.retrieved, res.failed)
    return res


def start_poller() -> threading.Thread | None:
    """Background reconciliation: every pacs_poll_minutes, look back pacs_lookback_hours."""
    s = get_settings()
    if not s.pacs_enabled or s.pacs_poll_minutes <= 0:
        return None

    def loop():
        time.sleep(30)  # let the receiver come up first (C-MOVE needs it)
        while True:
            now = datetime.now()
            try:
                run_query((now - timedelta(hours=s.pacs_lookback_hours)).date(), now.date(), "schedule")
            except PacsError as e:
                log.warning("Scheduled PACS query skipped: %s", e)
            except Exception:
                log.exception("Scheduled PACS query crashed")
            if s.pacs_fetch_wed_images:
                try:
                    fetch_missing_wed(days=max(1, s.pacs_lookback_hours // 24))
                except Exception:
                    log.exception("Scheduled WED image fetch failed")
            time.sleep(s.pacs_poll_minutes * 60)

    t = threading.Thread(target=loop, daemon=True, name="pacs-poller")
    t.start()
    return t


def echo() -> bool:
    """C-ECHO the PACS (connectivity check for the System page / CLI)."""
    from pynetdicom.sop_class import Verification

    ae = _new_ae()
    ae.add_requested_context(Verification)
    assoc = _associate(ae)
    try:
        st = assoc.send_c_echo()
        return st is not None and st.Status == 0x0000
    finally:
        assoc.release()
