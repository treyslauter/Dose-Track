"""CT protocol library management.

DoseTrack can't read a scanner's protocol tree directly (vendor exports are proprietary), but every dose
report names the protocol that was run. From those it builds each scanner's library as actually used:
protocol name, standard protocol it rolls up to, first/last use, volume, typical kVp, pitch, dose and noise.

Housekeeping flags:
  * unused      not run for 90 days or more: candidate to retire from the scanner;
  * rare        fewer than 3 exams in 90 days: check it is still needed;
  * duplicate   two or more protocols on the same scanner for the same standard exam (consolidation candidate,
                with their dose difference);
  * unmapped    not grouped under any standard protocol yet.
Status workflow per protocol: active -> review -> retire (asked to be removed) -> retired (confirmed removed);
each status change and each corrective action goes into the change log, which the drift charts show as markers.
"""

from __future__ import annotations

import csv
import io
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from .models import ProtocolChange, ScannerProtocol, Study
from .protocols import raw_name_for

UNUSED_DAYS = 90
RARE_N = 3
STATUSES = ("active", "review", "retire", "retired")
STATUS_LABELS = {"active": "In use", "review": "Under review", "retire": "Retire (requested)",
                 "retired": "Retired"}
CHANGE_KINDS = ("parameter change", "new protocol", "retired", "consolidated", "service / hardware", "other")


def _mode(vals: list[float]) -> list[float]:
    c = Counter(round(v, 3) for v in vals if v is not None)
    return [v for v, _ in c.most_common(3)]


def refresh(session: Session, modality: str = "CT") -> int:
    """Rebuild usage statistics for every scanner protocol (keeps status, notes and change history)."""
    now = datetime.now()
    recent = now - timedelta(days=UNUSED_DAYS)
    groups: dict[tuple[int, str], list[Study]] = defaultdict(list)
    for st in session.scalars(select(Study).options(joinedload(Study.protocol_mapping))
                              .where(Study.modality == modality)).unique():
        name = (raw_name_for(st) or "").strip()[:255]
        if name:
            groups[(st.device_id, name)].append(st)
    existing = {(p.device_id, p.name): p for p in session.scalars(select(ScannerProtocol))}
    for key, studies in groups.items():
        p = existing.get(key)
        if p is None:
            p = ScannerProtocol(device_id=key[0], name=key[1], status="active", n_studies=0, n_recent=0)
            session.add(p)
        dts = [s.study_datetime for s in studies if s.study_datetime]
        p.first_seen, p.last_seen = (min(dts), max(dts)) if dts else (None, None)
        p.n_studies = len(studies)
        p.n_recent = sum(1 for d in dts if d >= recent)
        sps = Counter(s.standard_protocol.id for s in studies if s.standard_protocol is not None)
        p.standard_protocol_id = sps.most_common(1)[0][0] if sps else None

        def med(attr):
            v = [getattr(s, attr) for s in studies if getattr(s, attr) is not None]
            return round(statistics.median(v), 2) if v else None

        p.median_ctdivol_mgy, p.median_dlp_mgycm = med("ctdivol_max_mgy"), med("dlp_total_mgycm")
        p.median_ssde_mgy, p.median_noise_hu = med("ssde_max_mgy"), med("global_noise_hu")
        main = [e for s in studies for e in s.events
                if not e.is_monitoring and (e.ctdivol_mgy or 0) >= 0.5]
        p.kvp_values = _mode([e.kvp for e in main])
        p.pitch_values = _mode([e.pitch for e in main])
        if p.status == "retired" and p.last_seen and p.updated_at and p.last_seen > p.updated_at:
            p.status = "review"  # a "retired" protocol was used again
            p.notes = ((p.notes or "") + f"\n[{now:%Y-%m-%d}] Used again after it was marked retired.").strip()
    session.flush()
    return len(groups)


def flags(p: ScannerProtocol, duplicates: set[int]) -> list[tuple[str, str]]:
    out = []
    if p.status == "retired":
        return out
    if p.last_seen and p.last_seen < datetime.now() - timedelta(days=UNUSED_DAYS):
        out.append(("unused", f"Not used for {(datetime.now() - p.last_seen).days} days: retire candidate"))
    elif p.n_recent < RARE_N:
        out.append(("rare", f"Only {p.n_recent} exam(s) in {UNUSED_DAYS} days"))
    if p.id in duplicates:
        out.append(("duplicate", "Another protocol on this scanner does the same exam: consolidation candidate"))
    if p.standard_protocol_id is None:
        out.append(("unmapped", "Not grouped under a standard protocol"))
    return out


def library(session: Session, device_id: int | None = None, show_retired: bool = False) -> dict:
    q = select(ScannerProtocol).options(joinedload(ScannerProtocol.device),
                                        joinedload(ScannerProtocol.standard_protocol))
    if device_id:
        q = q.where(ScannerProtocol.device_id == device_id)
    protos = session.scalars(q).unique().all()
    by_dev_sp: dict[tuple[int, int], list[ScannerProtocol]] = defaultdict(list)
    for p in protos:
        if p.standard_protocol_id and p.status not in ("retired",) and p.n_recent > 0:
            by_dev_sp[(p.device_id, p.standard_protocol_id)].append(p)
    duplicates = {p.id for grp in by_dev_sp.values() if len(grp) > 1 for p in grp}
    rows = []
    counts = Counter()
    for p in protos:
        if p.status == "retired" and not show_retired:
            counts["retired"] += 1
            continue
        fl = flags(p, duplicates)
        for k, _ in fl:
            counts[k] += 1
        dose_gap = None
        if p.id in duplicates:
            sib = [x.median_ctdivol_mgy for x in by_dev_sp[(p.device_id, p.standard_protocol_id)]
                   if x.median_ctdivol_mgy]
            if len(sib) > 1 and min(sib) > 0:
                dose_gap = round(max(sib) / min(sib), 2)
        rows.append({"p": p, "flags": fl, "dose_gap": dose_gap})
    rows.sort(key=lambda r: (r["p"].device.label if r["p"].device else "",
                             r["p"].standard_protocol.name if r["p"].standard_protocol else "~",
                             -r["p"].n_recent))
    # cross-scanner matrix: which protocol each scanner uses for each standard exam
    matrix: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for p in protos:
        if p.standard_protocol and p.status != "retired" and p.n_recent:
            matrix[p.standard_protocol.name][p.device.label].append(p.name)
    return {"rows": rows, "counts": counts, "matrix": {k: dict(v) for k, v in sorted(matrix.items())},
            "devices": sorted({p.device.label for p in protos if p.device})}


def set_status(session: Session, p: ScannerProtocol, status: str, user: str, note: str | None) -> ProtocolChange | None:
    if status not in STATUSES or status == p.status:
        if note:
            p.notes = ((p.notes or "") + f"\n[{datetime.now():%Y-%m-%d} {user}] {note}").strip()
        return None
    old = p.status
    p.status, p.updated_by, p.updated_at = status, user, datetime.now().replace(microsecond=0)
    p.notes = ((p.notes or "") + f"\n[{datetime.now():%Y-%m-%d} {user}] {STATUS_LABELS[old]} → "
               f"{STATUS_LABELS[status]}{': ' + note if note else ''}").strip()
    if status in ("retire", "retired"):
        ch = ProtocolChange(changed_on=datetime.now().date(), device_id=p.device_id,
                            standard_protocol_id=p.standard_protocol_id, scanner_protocol_id=p.id,
                            kind="retired", status="done" if status == "retired" else "planned",
                            description=f"{'Retired' if status == 'retired' else 'Retirement requested for'} "
                                        f"protocol \"{p.name}\"", reason=note, created_by=user)
        session.add(ch)
        return ch
    return None


EXPORT_COLUMNS = ["scanner", "protocol", "standard_protocol", "status", "first_used", "last_used", "exams",
                  "exams_last_90d", "kvp", "pitch", "median_ctdivol_mgy", "median_dlp_mgycm", "median_ssde_mgy",
                  "median_noise_hu", "flags", "notes"]


def export_csv(session: Session) -> str:
    lib = library(session, show_retired=True)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_COLUMNS)
    for r in lib["rows"]:
        p = r["p"]
        w.writerow([p.device.label if p.device else "", p.name,
                    p.standard_protocol.name if p.standard_protocol else "", p.status,
                    f"{p.first_seen:%Y-%m-%d}" if p.first_seen else "", f"{p.last_seen:%Y-%m-%d}" if p.last_seen else "",
                    p.n_studies, p.n_recent, "/".join(f"{v:g}" for v in p.kvp_values or []),
                    "/".join(f"{v:g}" for v in p.pitch_values or []), p.median_ctdivol_mgy or "",
                    p.median_dlp_mgycm or "", p.median_ssde_mgy or "", p.median_noise_hu or "",
                    "; ".join(t for _, t in r["flags"]), (p.notes or "").replace("\n", " | ")])
    return buf.getvalue()
