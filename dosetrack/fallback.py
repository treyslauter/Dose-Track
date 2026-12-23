"""Units that send no dose report (v0.16): where the dose comes from instead.

  * CT image headers (imagedose): CTDIvol and scan range from the first and last image of each series.
  * Dose screens (screenocr): the dose summary picture, read with a physicist's template.

Both are used only when no dose report (RDSR) exists for the exam, and are replaced when one arrives later.
Images reach DoseTrack two ways: the PACS reconciliation pulls them for exams that have no SR series after
fallback_wait_hours, or a forward rule pushes them to the receiver.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from pydicom.dataset import Dataset
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import DoseScreen, ImageSeriesDose, Study

log = logging.getLogger(__name__)


def has_report(db: Session, study_uid: str) -> bool:
    return any(st.dose_source in (None, "rdsr") and (st.events or st.dap_total_gycm2)
               for st in db.scalars(select(Study).where(Study.study_instance_uid == study_uid)))


def handle_image(db: Session, ds: Dataset, source: str = "") -> tuple[str, str]:
    """A CT image or secondary capture for an exam: dose screen -> OCR; CT image -> header values."""
    from . import imagedose, screenocr
    from .ssde import CT_IMAGE_CLASSES

    s = get_settings()
    uid = str(ds.get("StudyInstanceUID", "")).strip()
    if screenocr.is_dose_screen(ds):
        if not s.dose_screens:
            return "ignored", "dose screens are turned off"
        return screenocr.add_screen(db, ds, source)
    if str(ds.get("SOPClassUID", "")) in CT_IMAGE_CLASSES and s.image_dose_fallback:
        if has_report(db, uid):
            return "ignored", "dose report already received"
        return imagedose.add_image(db, ds)
    return "ignored", "not a CT image or dose screen"


# ----------------------------------------------------------------------------- PACS pull

SCREEN_SERIES_WORDS = ("dose", "patient protocol", "exam protocol", "screen", "summary", "report")


def _series(assoc, study_uid: str) -> list[dict]:
    from .pacs import _find

    q = Dataset()
    q.QueryRetrieveLevel = "SERIES"
    q.StudyInstanceUID = study_uid
    q.Modality = ""
    q.SeriesInstanceUID = ""
    q.SeriesDescription = ""
    q.SeriesNumber = ""
    q.NumberOfSeriesRelatedInstances = ""
    out = []
    for r in _find(assoc, q):
        uid = str(r.get("SeriesInstanceUID", "")).strip()
        if not uid:
            continue
        try:
            n = int(r.get("NumberOfSeriesRelatedInstances", 0) or 0)
        except (TypeError, ValueError):
            n = 0
        out.append({"uid": uid, "mod": str(r.get("Modality", "") or "").upper(),
                    "desc": str(r.get("SeriesDescription", "") or ""), "num": str(r.get("SeriesNumber", "") or ""),
                    "n": n})
    return out


def pick(assoc, study_uid: str) -> list[tuple[str, str]]:
    """(series, SOP) to retrieve: possible dose screens, and the first and last image of each CT series."""
    from .pacs import _NON_AXIAL, _series_instances

    s = get_settings()
    out = []
    for ser in _series(assoc, study_uid):
        desc = ser["desc"].lower()
        screen = ser["mod"] in ("SC", "OT") or any(w in desc for w in SCREEN_SERIES_WORDS) or ser["num"] in ("999", "997")
        if screen and s.dose_screens:
            out.extend((ser["uid"], sop) for sop in _series_instances(assoc, study_uid, ser["uid"])[:4])
        elif ser["mod"] == "CT" and s.image_dose_fallback and not any(k in desc for k in _NON_AXIAL if k != "lung window"):
            insts = _series_instances(assoc, study_uid, ser["uid"])
            ends = list(dict.fromkeys([insts[0], insts[-1]])) if insts else []
            out.extend((ser["uid"], sop) for sop in ends)
    return out


def fetch_study(study_uid: str) -> str:
    """Pull what the fallbacks need for one exam from PACS and build its dose record."""
    from pynetdicom import build_role, evt
    from pynetdicom.sop_class import (StudyRootQueryRetrieveInformationModelFind,
                                      StudyRootQueryRetrieveInformationModelGet,
                                      StudyRootQueryRetrieveInformationModelMove)

    from . import imagedose
    from .db import session_scope
    from .pacs import _associate, _new_ae
    from .screenocr import SC_CLASSES
    from .ssde import CT_IMAGE_CLASSES

    s = get_settings()
    ae = _new_ae()
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    assoc = _associate(ae)
    try:
        picked = pick(assoc, study_uid)
    finally:
        assoc.release()
    if not picked:
        with session_scope() as db:
            _mark_tried(db, study_uid)
        return "no CT series or dose screen in PACS"
    mode = s.pacs_retrieve.lower()
    got = {"n": 0}
    ae = _new_ae()
    handlers, ext_neg = None, None
    if mode == "get":
        ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
        ext_neg = []
        for uid in list(CT_IMAGE_CLASSES) + sorted(SC_CLASSES):
            ae.add_requested_context(uid)
            ext_neg.append(build_role(uid, scp_role=True))

        def on_store(event):
            ds = event.dataset
            ds.file_meta = event.file_meta
            try:
                with session_scope() as db:
                    handle_image(db, ds, "pacs-get")
                got["n"] += 1
            except Exception:
                log.exception("Fallback image handling failed")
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
    with session_scope() as db:
        _mark_tried(db, study_uid)
        if mode == "get":
            msg = imagedose.finalize(db, study_uid)
            return f"{got['n']} of {len(picked)} images used. {msg}"
    return f"{len(picked)} images requested by C-MOVE (finished by the receiver)"


def _mark_tried(db: Session, study_uid: str) -> None:
    """Remember that the fallbacks were tried for this exam so the hourly query does not repeat it."""
    if not db.scalar(select(ImageSeriesDose.id).where(ImageSeriesDose.study_uid == study_uid)):
        db.add(ImageSeriesDose(study_uid=study_uid[:64], series_uid=f"tried:{study_uid}"[:64], n_images=0,
                               values={"skip": "fallback tried", "tried_at": datetime.now().isoformat()},
                               status="skipped"))


def already_tried(db: Session, study_uids: list[str]) -> set[str]:
    if not study_uids:
        return set()
    a = set(db.scalars(select(ImageSeriesDose.study_uid).where(ImageSeriesDose.study_uid.in_(study_uids))))
    b = set(db.scalars(select(DoseScreen.study_uid).where(DoseScreen.study_uid.in_(study_uids))))
    c = set(db.scalars(select(Study.study_instance_uid).where(Study.study_instance_uid.in_(study_uids),
                                                              Study.dose_source.is_(None))))
    return a | b | c


def fetch_missing(no_report: dict[str, datetime | None]) -> dict:
    """For exams in PACS with no dose report after fallback_wait_hours, try the fallbacks once each."""
    from .db import session_scope

    s = get_settings()
    if not (s.image_dose_fallback or s.dose_screens) or not no_report:
        return {"studies": 0, "done": 0, "failed": 0}
    cut = datetime.now() - timedelta(hours=s.fallback_wait_hours)
    due = [u for u, t in no_report.items() if t is None or t <= cut]
    with session_scope() as db:
        tried = already_tried(db, due)
    todo = [u for u in due if u not in tried][:200]
    done = failed = 0
    for uid in todo:
        try:
            log.info("No dose report for %s: %s", uid, fetch_study(uid))
            done += 1
        except Exception:
            log.exception("Fallback fetch failed for %s", uid)
            failed += 1
    return {"studies": len(todo), "done": done, "failed": failed}


def sweep() -> None:
    """Periodic: finish image-header studies pushed to the receiver; delete old unconfirmed screen images
    and expired localizer pictures."""
    from . import anatomy, imagedose, screenocr
    from .db import session_scope

    with session_scope() as db:
        n = imagedose.finalize_due(db)
        m = screenocr.purge_old(db)
        k = anatomy.purge_localizers(db)
    if n or m:
        log.info("Fallback sweep: %d image-header studies finished, %d old screen images deleted", n, m)
    if k:
        log.info("%d localizer pictures older than the retention period deleted", k)


def start_sweeper():
    import threading
    import time

    s = get_settings()
    if s.fallback_sweep_minutes <= 0:
        return None

    def loop():
        time.sleep(60)
        while True:
            try:
                sweep()
            except Exception:
                log.exception("Fallback sweep failed")
            time.sleep(s.fallback_sweep_minutes * 60)

    t = threading.Thread(target=loop, daemon=True, name="fallback-sweeper")
    t.start()
    return t
