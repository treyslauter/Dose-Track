"""Re-read saved dose reports with the current parser and code aliases (v0.15).

Every received report is archived on disk (DOSETRACK_KEEP_RAW_OBJECTS, default on). After an upgrade that reads a
vendor quirk better, or after a physicist adds a code alias, this applies the improvement to past exams:

  * stored reports: values are refreshed by Irradiation Event UID. A value is updated when the report now gives
    one; a value is never blanked. Physicist edits (scan ranges, size overrides, skin-map corrections) are kept.
  * reports that previously failed to parse are tried again and, if they now parse, are added as new studies.
  * derived numbers (SSDE, organ dose, skin dose, CMS1074) and alert rules are recomputed for changed studies.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import pydicom
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import codealias
from .alerts import evaluate_study
from .ingest import EVENT_FIELDS, PROJ_TOTALS, _derive, _ingest, keep_everything
from .models import Device, IrradiationEvent, ReceivedObject, Study
from .rdsr.parser import RDSRParseError, parse_dataset

log = logging.getLogger(__name__)
# never overwritten from a report when the stored value came from elsewhere (PACS images, physicist)
_KEEP_IF_SET = {"wed_cm"}


@dataclass
class Result:
    studies: int = 0
    reports: int = 0
    changed_studies: int = 0
    values_filled: int = 0
    values_changed: int = 0
    events_added: int = 0
    retried: int = 0
    recovered: int = 0
    missing_files: int = 0
    errors: list[str] = field(default_factory=list)
    new_alerts: int = 0

    def as_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    def summary(self) -> str:
        s = (f"{self.reports} reports re-read for {self.studies} studies: {self.changed_studies} studies changed, "
             f"{self.values_filled} values filled in, {self.values_changed} updated, {self.events_added} events added")
        if self.retried:
            s += f"; {self.recovered} of {self.retried} earlier failures now read"
        if self.missing_files:
            s += f"; {self.missing_files} archived files missing"
        if self.new_alerts:
            s += f"; {self.new_alerts} new alerts"
        return s


def _same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, (int, float)):
        return abs(a - b) <= 1e-3 * max(1e-9, abs(a))  # 0.1 %: rounding differences are not changes
    return a == b


def _apply(old, new, res: Result, keep_if_set: bool = False):
    """Return the value to store, counting fills and changes."""
    if new is None:
        return old
    if old is None:
        res.values_filled += 1
        return new
    if keep_if_set or _same(old, new):
        return old
    res.values_changed += 1
    return new


def reparse_study(db: Session, study: Study, res: Result, aliases: dict) -> bool:
    objs = db.scalars(select(ReceivedObject).where(ReceivedObject.study_id == study.id,
                                                   ReceivedObject.status.in_(("stored", "merged")))
                      .order_by(ReceivedObject.id)).all()
    reps = []
    for o in objs:
        if not o.path or not Path(o.path).exists():
            res.missing_files += 1
            continue
        try:
            ds = pydicom.dcmread(o.path, force=True)
            reps.append((o, ds, parse_dataset(ds, aliases)))
        except (RDSRParseError, Exception) as e:  # noqa: BLE001 - one bad file never stops the run
            res.errors.append(f"{Path(o.path).name}: {e}"[:200])
    if not reps:
        return False
    res.studies += 1
    res.reports += len(reps)
    before = (res.values_filled, res.values_changed, res.events_added)
    by_uid = {e.event_uid: e for e in study.events}
    for _o, _ds, rep in reps:
        for pe in rep.events:
            ev = by_uid.get(pe.event_uid)
            if ev is None:
                ev = IrradiationEvent(event_uid=pe.event_uid, **{f: getattr(pe, f) for f in EVENT_FIELDS})
                if pe.ssde_mgy is not None:
                    ev.ssde_source = "rdsr"
                study.events.append(ev)
                by_uid[pe.event_uid] = ev
                res.events_added += 1
                continue
            for f in EVENT_FIELDS:
                setattr(ev, f, _apply(getattr(ev, f), getattr(pe, f), res, f in _KEEP_IF_SET))
    # totals from the report covering the most events (same rule as ingest)
    _o, _ds, best = max(reps, key=lambda t: len(t[2].events))
    if best.kind == "projection":
        for f in PROJ_TOTALS:
            setattr(study, f, _apply(getattr(study, f), getattr(best, f), res))
    else:
        study.dlp_total_mgycm = _apply(study.dlp_total_mgycm, best.dlp_total_mgycm, res)
    db.flush()
    # extras and issues are rebuilt from the reports (an alias may have moved an item into a named column)
    study.extras, study.data_issues = None, None
    for ev in study.events:
        ev.extras = None
    for o, _ds, rep in reps:
        keep_everything(db, study, rep, o.sop_instance_uid, study.device)
    changed = (res.values_filled, res.values_changed, res.events_added) != before
    if changed:
        res.changed_studies += 1
        _derive(db, study)
        res.new_alerts += len(evaluate_study(db, study))
    return changed


def retry_failures(db: Session, res: Result) -> None:
    rows = db.scalars(select(ReceivedObject).where(ReceivedObject.status == "error",
                                                   ReceivedObject.path.is_not(None))).all()
    for o in rows:
        if not Path(o.path).exists():
            res.missing_files += 1
            continue
        res.retried += 1
        try:
            ds = pydicom.dcmread(o.path, force=True)
        except Exception as e:  # noqa: BLE001
            res.errors.append(f"{Path(o.path).name}: {e}"[:200])
            continue
        out = _ingest(ds, "reparse", db, archive=False)
        if out.status in ("stored", "merged"):
            res.recovered += 1
            o.status = "retried"
            o.detail = ((o.detail or "") + f" | read on re-read {datetime.now():%Y-%m-%d %H:%M}")[:4000]
            newest = db.scalar(select(ReceivedObject).where(ReceivedObject.source == "reparse",
                                                            ReceivedObject.sop_instance_uid == o.sop_instance_uid)
                               .order_by(ReceivedObject.id.desc()))
            if newest is not None and not newest.path:
                newest.path = o.path


def run(db: Session, device_ids: list[int] | None = None, since: datetime | None = None,
        study_ids: list[int] | None = None, retry: bool = True, progress=None) -> Result:
    res = Result()
    aliases = codealias.as_map(codealias.load(db))
    q = select(Study).order_by(Study.id)
    if device_ids:
        q = q.where(Study.device_id.in_(device_ids))
    if since:
        q = q.where(Study.study_datetime >= since)
    if study_ids:
        q = q.where(Study.id.in_(study_ids))
    ids = list(db.scalars(q.with_only_columns(Study.id)))
    for n, sid in enumerate(ids, 1):
        st = db.get(Study, sid)
        if st is None:
            continue
        try:
            with db.begin_nested():
                reparse_study(db, st, res, aliases)
        except Exception as e:  # noqa: BLE001
            log.exception("Re-read failed for study %s", sid)
            res.errors.append(f"study {sid}: {e}"[:200])
        if progress and n % 25 == 0:
            progress(n, len(ids), res)
    if retry and not study_ids:
        retry_failures(db, res)
    from .chartbuilder import reset_extras

    reset_extras()
    return res


# ------------------------------------------------------------------ background run for the web page

STATUS: dict = {"running": False}
_LOCK = threading.Lock()


def start_background(device_ids: list[int] | None, user: str | None) -> bool:
    if not _LOCK.acquire(blocking=False):
        return False
    STATUS.clear()
    STATUS.update(running=True, started=datetime.now().strftime("%Y-%m-%d %H:%M"), by=user, done=0, total=None,
                  devices=device_ids or [])

    def work():
        from .db import session_scope

        try:
            with session_scope() as s:
                def prog(n, total, r):
                    STATUS.update(done=n, total=total, partial=r.summary())

                r = run(s, device_ids=device_ids, progress=prog)
            STATUS.update(running=False, finished=datetime.now().strftime("%Y-%m-%d %H:%M"), result=r.as_dict(),
                          summary=r.summary())
        except Exception as e:  # noqa: BLE001
            log.exception("Background re-read failed")
            STATUS.update(running=False, error=str(e)[:300])
        finally:
            _LOCK.release()

    threading.Thread(target=work, name="dosetrack-reparse", daemon=True).start()
    return True


def devices_with_code(db: Session, key: str) -> list[int]:
    from .models import ReportCode

    ids: set[int] = set()
    for r in db.scalars(select(ReportCode).where(ReportCode.key == key)):
        ids.update(r.device_ids or [])
    return sorted(i for i in ids if db.get(Device, i) is not None)
