"""Physicist case review queue (v0.14): one inbox, ranked by priority.

Everything that is waiting for a physicist, from every part of DoseTrack:
  * open alerts for physicists (group leaders only, not snoozed), with any technologist reason
  * skin dose follow-ups: due or overdue plan items, and high-dose alerts with no follow-up started
  * drift signals still open
  * protocol change proposals waiting for approval; changes whose before/after comparison is ready
  * reports ready to sign
  * physics surveys overdue, due soon, or out of tolerance / drifting
  * scanner protocol names waiting to be mapped to a standard exam

Priority (0–100) = base for the kind and severity + age, so nothing sits at the bottom for ever. P1 ≥ 80,
P2 ≥ 55, P3 below. Keyboard: j/k move, Enter open, a appropriate, x action needed, f false alarm, s skin follow-up,
? help.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from .models import (Alert, FleetSignal, PhysicsReport, ProtocolMapping, ProtocolProposal, SkinFollowup, Study)

SEV_BASE = {"critical": 85, "warning": 58, "notice": 30}


def _age(dt: datetime | None, now: datetime) -> float:
    return max((now - dt).total_seconds() / 86400, 0) if dt else 0.0


def _age_text(days: float) -> str:
    if days < 1 / 24:
        return "just now"
    if days < 1:
        return f"{int(days * 24)} h"
    return f"{int(days)} d"


def tier(p: float) -> int:
    return 1 if p >= 80 else (2 if p >= 55 else 3)


def items(db: Session, username: str, device_ids: list[int] | None = None, now: datetime | None = None) -> list[dict]:
    from . import followup as FU
    from . import surveys
    from .hygiene import group_counts
    from .reports import title as report_title
    from .tech import NEEDS_PHYSICIST, REASONS

    now = now or datetime.now()
    out: list[dict] = []

    # alerts
    q = (select(Alert).options(joinedload(Alert.study).joinedload(Study.device), joinedload(Alert.rule))
         .join(Study).where(Alert.status == "open", Alert.group_id.is_(None),
                            or_(Alert.snoozed_until.is_(None), Alert.snoozed_until <= now),
                            or_(Alert.routed_to.is_(None), Alert.routed_to.like("%physicist%"))))
    if device_ids is not None:
        q = q.where(Study.device_id.in_(device_ids or [-1]))
    alerts = list(db.scalars(q.limit(500)).unique())
    groups = group_counts(db, [a.id for a in alerts])
    started = {f.alert_id: f for f in db.scalars(select(SkinFollowup))}
    for a in alerts:
        n_rel, top = groups.get(a.id, (0, a.severity))
        sev = top if SEV_BASE.get(top, 0) > SEV_BASE.get(a.severity, 0) else a.severity
        age = _age(a.created_at, now)
        p = SEV_BASE.get(sev, 30) + min(age * 2, 15)
        why = []
        if a.requires_followup and a.id not in started:
            p += 10
            why.append("skin follow-up not started")
        if a.reason_code in NEEDS_PHYSICIST:
            p += 8
            why.append(f"technologist: {REASONS.get(a.reason_code)}" + (f" ({a.reason_text})" if a.reason_text else ""))
        elif a.reason_code:
            p -= 6
            why.append(f"technologist: {REASONS.get(a.reason_code)}")
        if n_rel:
            why.append(f"+{n_rel} related")
        st = a.study
        out.append({"key": f"alert:{a.id}", "kind": "alert", "id": a.id, "prio": round(min(p, 100)),
                    "severity": sev, "title": a.title,
                    "subtitle": f"{st.device.label if st and st.device else ''} · "
                                f"{st.study_datetime:%Y-%m-%d %H:%M} · acc {st.accession_number or '—'}" if st else "",
                    "why": "; ".join(why), "age": _age_text(age), "link": f"/alerts/{a.id}",
                    "followup": a.requires_followup, "study_id": a.study_id})

    # skin follow-ups due
    fq = select(SkinFollowup).options(joinedload(SkinFollowup.study)).where(SkinFollowup.status == "open")
    for f in db.scalars(fq):
        if device_ids is not None and f.study and f.study.device_id not in device_ids:
            continue
        nd = FU.next_due(f)
        if nd is None:
            p, why = 60, "all plan items done: record the finding and complete"
        else:
            days = (nd - now.date()).days
            if days > 3:
                continue
            p = 62 + (min(-days * 3, 25) if days < 0 else 0)
            item = next(x["what"] for x in f.plan if not x.get("done") and x["due"] == nd.isoformat())
            why = (f"overdue {-days} d: " if days < 0 else f"due {nd:%Y-%m-%d}: ") + item
        out.append({"key": f"fu:{f.id}", "kind": "followup", "id": f.id, "prio": round(min(p, 100)),
                    "severity": "warning", "title": (f"Skin follow-up, peak skin dose {f.psd_gy:.1f} Gy" if f.psd_gy is not None
                              else f"Skin follow-up, Ka,r {f.kar_gy or 0:.1f} Gy (no skin dose map)"),
                    "subtitle": f"acc {f.study.accession_number if f.study else '—'} · {f.site or 'site not mapped'}",
                    "why": why, "age": _age_text(_age(f.created_at, now)), "link": f"/followups/{f.id}"})

    # drift signals
    sq = select(FleetSignal).options(joinedload(FleetSignal.device), joinedload(FleetSignal.standard_protocol)).where(
        FleetSignal.status == "open")
    if device_ids is not None:
        sq = sq.where(FleetSignal.device_id.in_(device_ids or [-1]))
    for s in db.scalars(sq.limit(200)):
        age = _age(s.created_at, now)
        out.append({"key": f"drift:{s.id}", "kind": "drift", "id": s.id, "prio": round(min(48 + age, 75)),
                    "severity": "notice", "title": f"Drift: {s.metric} {s.direction} on {s.device.label}",
                    "subtitle": s.standard_protocol.name if s.standard_protocol else "",
                    "why": f"{s.rule.replace('_', ' ')}, week of {s.week_start:%Y-%m-%d}", "age": _age_text(age),
                    "link": "/fleet/drift"})

    # protocol proposals
    for pp in db.scalars(select(ProtocolProposal).where(ProtocolProposal.status.in_(("submitted", "implemented")))):
        if device_ids is not None and pp.device_id and pp.device_id not in device_ids:
            continue
        if pp.status == "submitted":
            age = _age(pp.proposed_at, now)
            mine = pp.proposed_by == username
            out.append({"key": f"prop:{pp.id}", "kind": "proposal", "id": pp.id,
                        "prio": round(min((40 if mine else 56) + age * 2, 80)), "severity": "notice",
                        "title": f"Approve protocol change: {pp.title}",
                        "subtitle": f"proposed by {pp.proposed_by}" + (" (you)" if mine else ""),
                        "why": _pred_text(pp), "age": _age_text(age), "link": f"/protocol-changes/{pp.id}"})
        elif pp.comparison and pp.comparison.get("enough"):
            out.append({"key": f"prop:{pp.id}", "kind": "proposal", "id": pp.id, "prio": 42, "severity": "notice",
                        "title": f"Before/after ready: {pp.title}", "subtitle": "comparison has enough exams",
                        "why": _cmp_text(pp), "age": _age_text(_age(pp.compared_at, now)),
                        "link": f"/protocol-changes/{pp.id}"})

    # reports to sign
    for r in db.scalars(select(PhysicsReport).where(PhysicsReport.status == "draft")):
        age = _age(r.generated_at, now)
        out.append({"key": f"report:{r.id}", "kind": "report", "id": r.id, "prio": round(min(50 + age * 2, 85)),
                    "severity": "notice", "title": f"Sign: {report_title(r)}", "subtitle": f"generated {r.generated_at:%Y-%m-%d}",
                    "why": f"{r.data.get('exams', 0)} exams, {len(r.data.get('significant', []))} significant events",
                    "age": _age_text(age), "link": f"/reports/{r.id}"})

    # surveys
    for u in surveys.unit_status(db, device_ids=device_ids):
        flags = u["flags"]
        if any(f[0] == "out_of_tolerance" for f in flags):
            p, why = 66, flags[0][1]
        elif flags:
            p, why = 52, flags[0][1]
        elif u["due"] == "overdue":
            p, why = 45, "no survey in the last 12 months" if u["last"] else "no survey recorded"
        elif u["due"] == "due soon":
            p, why = 30, f"survey due by {u['next_due']:%Y-%m-%d}"
        else:
            continue
        out.append({"key": f"survey:{u['device'].id}", "kind": "survey", "id": u["device"].id, "prio": p,
                    "severity": "notice", "title": f"Physics survey: {u['device'].label}",
                    "subtitle": f"last {u['last'].survey_date:%Y-%m-%d}" if u["last"] else "never",
                    "why": why, "age": f"{u['age_days']} d" if u["age_days"] is not None else "—",
                    "link": f"/surveys?device={u['device'].id}"})

    # v0.16: dose screens (units with no dose report): templates to draw, reads to check, values to confirm
    from .models import DoseScreen
    from .screenocr import layout_label

    scr_rows = db.execute(select(DoseScreen.status, DoseScreen.layout_key, func.count(), func.min(DoseScreen.received_at),
                                 func.min(DoseScreen.id))
                          .where(DoseScreen.status.in_(("needs_template", "needs_review", "read")),
                                 DoseScreen.image_path.is_not(None))
                          .group_by(DoseScreen.status, DoseScreen.layout_key)).all()
    for status, key, n, oldest, first_id in scr_rows:
        age = _age(oldest, now)
        base, title, why = {
            "needs_template": (55, f"Draw a dose screen template: {layout_label(key)}",
                               "this unit sends no dose report; its exams have no dose values until the boxes are drawn"),
            "needs_review": (60, f"Check {n} dose screen(s) the OCR could not read: {layout_label(key)}",
                             "a value failed to read or looks implausible (software update moved values?)"),
            "read": (35, f"Confirm {n} dose screen value set(s): {layout_label(key)}",
                     "read by OCR and stored as unconfirmed; the picture is deleted once confirmed"),
        }[status]
        out.append({"key": f"screen:{status}:{first_id}", "kind": "screen", "id": first_id,
                    "prio": round(min(base + age * 2, 80)), "severity": "notice", "title": title,
                    "subtitle": f"{n} screen(s), oldest {oldest:%Y-%m-%d}" if oldest else f"{n} screen(s)",
                    "why": why, "age": _age_text(age),
                    "link": f"/screens/{first_id}" + ("/template" if status == "needs_template" else "")})

    # protocol names waiting for mapping
    n_unmapped = db.scalar(select(func.count()).select_from(ProtocolMapping).where(
        ProtocolMapping.status.in_(("unmapped", "suggested")))) or 0
    if n_unmapped:
        out.append({"key": "mapping", "kind": "mapping", "id": 0, "prio": min(20 + n_unmapped, 50), "severity": "notice",
                    "title": f"{n_unmapped} protocol names waiting to be mapped", "subtitle": "Protocols",
                    "why": "unmapped exams are left out of reference levels and scorecards", "age": "—",
                    "link": "/protocols?status=review"})

    out.sort(key=lambda x: (-x["prio"], x["key"]))
    for x in out:
        x["tier"] = tier(x["prio"])
    return out


def _pred_text(pp: ProtocolProposal) -> str:
    c = (pp.predicted or {}).get("change_pct", {})
    bits = []
    if c.get("ctdivol_mgy") is not None:
        bits.append(f"CTDIvol {c['ctdivol_mgy']:+d} %")
    if c.get("noise_hu") is not None:
        bits.append(f"noise {c['noise_hu']:+d} %")
    return "predicted " + ", ".join(bits) if bits else ""


def _cmp_text(pp: ProtocolProposal) -> str:
    for r in (pp.comparison or {}).get("rows", []):
        if r["key"] == "ctdivol_norm" and r["change_pct"] is not None:
            return f"CTDIvol at reference size {r['change_pct']:+.1f} % (predicted {r['predicted_pct']:+d} %)" \
                if r["predicted_pct"] is not None else f"CTDIvol at reference size {r['change_pct']:+.1f} %"
    return ""
