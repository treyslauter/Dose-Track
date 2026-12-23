"""Alert hygiene (v0.13): keep alerts few, relevant and actionable, so the ones that matter still get read.

1. One alert per problem: alerts on the same patient and modality within ALERT_EPISODE_HOURS are grouped under
   the first one (the leader). Lists show the leader with "+N related"; acknowledging it closes the group.
   Cumulative rules already fire once per patient per window and threshold (alerts.evaluate_study).
2. Delivery tiers: critical alerts go out immediately, warnings in a daily digest, notices stay in the app.
   A rule can override its tier.
3. Expected-high protocols: generic technique limits are replaced by expected_factor x the protocol's own reference
   level (never lower than the generic limit). Patient-safety limits (skin dose, Ka,r, summed CTDIvol, cumulative
   totals) are never relaxed.
4. Feedback: every closed alert records an outcome (appropriate / action taken / false alarm). Rules closed as
   "appropriate, no action" most of the time are flagged with a suggested new threshold.
5. Fatigue dashboard: alerts per 100 exams by rule, scanner and role, time to acknowledge, backlog.
6. Routing: each alert is for the roles that can act on it (technologist for technique, physicist for skin dose,
   follow-up and cumulative). Per-role e-mail lists.
7. Snooze with a reason and an expiry, for one alert or for a rule (optionally one scanner or protocol).
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import Alert, AlertRule, AlertSnooze, Device, Study

ALERT_EPISODE_HOURS = 24
DELIVERY = {"immediate": "Immediately (e-mail / webhook)", "digest": "Daily digest", "inapp": "In the app only"}
DELIVERY_BY_SEVERITY = {"critical": "immediate", "warning": "digest", "notice": "inapp"}
ROLES_ROUTABLE = {"technologist": "Technologists", "physicist": "Physicists"}
OUTCOMES = {"appropriate": "Appropriate, no action needed", "action": "Action taken (follow-up, protocol, coaching)",
            "false_alarm": "False alarm (data or rule problem)"}
# metrics that describe technique / protocol choice (relaxed for expected-high exams); everything else is a
# patient-safety limit and is never relaxed
TECHNIQUE_METRICS = {"ctdivol_mgy", "ssde_mgy", "dlp_mgycm", "kap_gycm2", "fluoro_time_min", "effective_dose_msv",
                     "cms_size_adjusted_dlp"}
DRL_FOR_METRIC = {"ctdivol_mgy": "drl_ctdivol_mgy", "ssde_mgy": "drl_ctdivol_mgy", "dlp_mgycm": "drl_dlp_mgycm",
                  "kap_gycm2": "drl_kap_gycm2"}
# metrics a technologist can do something about at the scanner
TECH_METRICS = {"ctdivol_mgy", "ssde_mgy", "dlp_mgycm", "monitoring_ctdivol_mgy", "ctdivol_sum_mgy"}
SUGGEST_MIN_CLOSED = 20
SUGGEST_APPROPRIATE_SHARE = 0.9


def delivery_for(rule: AlertRule) -> str:
    return rule.delivery if rule.delivery in DELIVERY else DELIVERY_BY_SEVERITY.get(rule.severity, "digest")


def route_for(rule: AlertRule) -> str:
    if rule.route_to:
        roles = [r for r in rule.route_to.split(",") if r in ROLES_ROUTABLE]
        if roles:
            return ",".join(roles)
    if rule.scope == "cumulative" or rule.requires_followup or rule.metric not in TECH_METRICS:
        return "physicist"
    return "technologist,physicist"


def expected_high_threshold(rule: AlertRule, study: Study, thr: float) -> tuple[float, str]:
    """Threshold for an expected-high standard protocol (unchanged for everything else)."""
    sp = study.standard_protocol
    if (sp is None or not sp.expected_high or rule.scope == "cumulative" or rule.metric not in TECHNIQUE_METRICS
            or rule.standard_protocol_id):  # protocol-specific rules already use that protocol's own level
        return thr, ""
    factor = sp.expected_factor or 2.0
    drl = getattr(sp, DRL_FOR_METRIC.get(rule.metric, ""), None) if rule.metric in DRL_FOR_METRIC else None
    new = max(thr, factor * drl) if drl else thr * factor
    basis = f"{factor:g} × this protocol's reference level ({drl:g})" if drl else f"{factor:g} × the generic limit"
    return new, f"Expected-high exam ({sp.name}): compared with {basis} = {new:.4g} instead of {thr:.4g}."


def _active_snooze(session: Session, rule: AlertRule, study: Study, now: datetime) -> AlertSnooze | None:
    q = select(AlertSnooze).where(AlertSnooze.active.is_(True), AlertSnooze.until > now,
                                  or_(AlertSnooze.rule_id.is_(None), AlertSnooze.rule_id == rule.id),
                                  or_(AlertSnooze.device_id.is_(None), AlertSnooze.device_id == study.device_id))
    sp_id = study.standard_protocol.id if study.standard_protocol else None
    q = q.where(or_(AlertSnooze.standard_protocol_id.is_(None), AlertSnooze.standard_protocol_id == sp_id))
    return session.scalars(q.order_by(AlertSnooze.until.desc())).first()


def apply(session: Session, alert: Alert, rule: AlertRule, study: Study) -> None:
    """Route, tier, group and (if a rule snooze applies) snooze a newly created alert."""
    now = datetime.now().replace(microsecond=0)
    alert.routed_to = route_for(rule)
    alert.delivery = delivery_for(rule)
    lo, hi = study.study_datetime - timedelta(hours=ALERT_EPISODE_HOURS), study.study_datetime + timedelta(hours=ALERT_EPISODE_HOURS)
    leader = session.scalars(
        select(Alert).join(Study, Alert.study_id == Study.id).where(
            Alert.patient_id == study.patient_id, Alert.group_id.is_(None), Alert.status == "open",
            Study.modality == study.modality, Study.study_datetime >= lo, Study.study_datetime <= hi)
        .order_by(Alert.id)).first()
    if leader is not None and leader is not alert:
        from .alerts import SEVERITIES

        if SEVERITIES.index(alert.severity) > SEVERITIES.index(leader.severity):
            # the most severe alert leads the group, so lists and e-mails show the problem at its worst
            for m in group_members(session, leader):
                m.group_id = alert.id
            leader.group_id = alert.id
        else:
            alert.group_id = leader.id
    if alert.severity != "critical":
        sz = _active_snooze(session, rule, study, now)
        if sz is not None:
            alert.snoozed_until, alert.snoozed_by = sz.until, sz.created_by
            alert.snooze_reason = f"Rule snoozed: {sz.reason}"


# ------------------------------------------------------------------------------------------------ queries


def is_snoozed(a: Alert, now: datetime | None = None) -> bool:
    return bool(a.snoozed_until and a.snoozed_until > (now or datetime.now()))


def group_members(session: Session, leader: Alert) -> list[Alert]:
    return session.scalars(select(Alert).where(Alert.group_id == leader.id).order_by(Alert.id)).all()


def group_counts(session: Session, leader_ids: list[int]) -> dict[int, tuple[int, str]]:
    """leader id -> (number of related alerts, highest severity in the group)."""
    from .alerts import SEVERITIES

    out: dict[int, tuple[int, str]] = {}
    if not leader_ids:
        return out
    for gid, sev in session.execute(select(Alert.group_id, Alert.severity).where(Alert.group_id.in_(leader_ids))):
        n, top = out.get(gid, (0, "notice"))
        out[gid] = (n + 1, sev if SEVERITIES.index(sev) > SEVERITIES.index(top) else top)
    return out


def close(session: Session, a: Alert, status: str, username: str, outcome: str | None, note: str = "") -> int:
    """Acknowledge or resolve an alert and the rest of its group. Returns the number of alerts closed."""
    from .alerts import SEVERITIES

    now = datetime.now().replace(microsecond=0)
    members = group_members(session, a) if a.group_id is None else []
    rank = SEVERITIES.index(a.severity) if a.severity in SEVERITIES else 0
    # a more severe alert in the group is never closed along with a milder leader: it becomes the new leader
    higher = [m for m in members if m.status == "open" and SEVERITIES.index(m.severity) > rank]
    if higher:
        new_leader = higher[0]
        new_leader.group_id = None
        for m in members:
            if m is not new_leader and m.status == "open" and SEVERITIES.index(m.severity) > rank:
                m.group_id = new_leader.id
    items = [a] + [m for m in members if m not in higher]
    for x in items:
        if x.status == "open" or (status == "resolved" and x.status == "acknowledged"):
            if x.status == "open":
                x.acknowledged_by, x.acknowledged_at = username, now
            x.status = status
            if status == "resolved":
                x.resolved_by, x.resolved_at = username, now
            if outcome in OUTCOMES and not x.outcome:
                x.outcome = outcome
            if x is not a and note:
                stamp = f"[{now:%Y-%m-%d %H:%M} {username}] Closed with the group: {note}"
                x.notes = f"{x.notes}\n{stamp}" if x.notes else stamp
    return len(items)


def snooze_alert(a: Alert, days: int, reason: str, username: str) -> None:
    a.snoozed_until = datetime.now().replace(microsecond=0) + timedelta(days=max(1, min(365, days)))
    a.snooze_reason, a.snoozed_by = reason.strip()[:500], username


# ------------------------------------------------------------------------------------------------ digest


def digest_items(session: Session, role: str | None = None) -> list[Alert]:
    now = datetime.now()
    q = select(Alert).where(Alert.delivery == "digest", Alert.digested_at.is_(None), Alert.status == "open",
                            Alert.group_id.is_(None), or_(Alert.snoozed_until.is_(None), Alert.snoozed_until <= now))
    rows = session.scalars(q.order_by(Alert.created_at)).all()
    return [a for a in rows if role is None or role in (a.routed_to or "physicist").split(",")]


def render_digest(items: list[Alert], base_url: str) -> tuple[str, str]:
    by_rule: dict[str, list[Alert]] = defaultdict(list)
    for a in items:
        by_rule[a.rule.name if a.rule else a.metric].append(a)
    lines = [f"{len(items)} new alert(s) since the last digest, grouped by rule. No patient details are included.", ""]
    for name, al in sorted(by_rule.items(), key=lambda kv: -len(kv[1])):
        lines.append(f"• {name}: {len(al)}")
        for a in al[:5]:
            lines.append(f"    {a.study.device.label} · {a.study.study_datetime:%d %b %H:%M} · {base_url.rstrip('/')}/alerts/{a.id}")
        if len(al) > 5:
            lines.append(f"    … and {len(al) - 5} more")
    lines += ["", f"All open alerts: {base_url.rstrip('/')}/alerts"]
    return f"[DoseTrack] Daily digest: {len(items)} alert(s)", "\n".join(lines)


def send_digest(session: Session) -> dict:
    from .config import get_settings
    from .notify import send_text_to

    s = get_settings()
    out = {}
    now = datetime.now().replace(microsecond=0)
    for role in ROLES_ROUTABLE:
        items = digest_items(session, role)
        if not items:
            continue
        subj, body = render_digest(items, s.base_url)
        if send_text_to(role, subj, body):
            out[role] = len(items)
    for a in digest_items(session):  # everything that was eligible is marked, so it is not sent twice
        a.digested_at = now
    return out


def start_digest_scheduler():
    """Background thread: send the daily digest at DOSETRACK_DIGEST_HOUR (local time; -1 = off)."""
    import logging
    import threading
    import time

    from .config import get_settings
    from .db import session_scope

    hour = get_settings().digest_hour
    if hour < 0:
        return None

    def loop():
        last = None
        while True:
            now = datetime.now()
            if now.hour == hour and last != now.date():
                try:
                    with session_scope() as s:
                        r = send_digest(s)
                    logging.getLogger(__name__).info("Alert digest sent: %s", r)
                except Exception:
                    logging.getLogger(__name__).exception("Alert digest failed")
                last = now.date()
            time.sleep(300)

    t = threading.Thread(target=loop, daemon=True, name="alert-digest")
    t.start()
    return t


# ------------------------------------------------------------------------------------------------ statistics


def _pct(vals, q):
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, round(q * (len(s) - 1))))] if s else None


def suggest_threshold(rule: AlertRule, closed: list[Alert]) -> dict | None:
    """If a rule is closed as 'appropriate' most of the time, suggest a higher threshold that would have avoided
    most of those alerts while still catching every alert that led to action."""
    known = [a for a in closed if a.outcome]
    if len(known) < SUGGEST_MIN_CLOSED:
        return None
    appr = [a.value for a in known if a.outcome == "appropriate"]
    act = [a.value for a in known if a.outcome == "action"]
    share = len(appr) / len(known)
    if share < SUGGEST_APPROPRIATE_SHARE or rule.severity == "critical":
        return None
    cand = _pct(appr, 0.8)
    if act:
        cand = min(cand, min(act) * 0.99)
    if cand is None or cand <= rule.threshold * 1.02:
        return {"share": share, "n": len(known), "value": None,
                "text": f"{share:.0%} of {len(known)} closed alerts needed no action, but the actionable ones sit "
                        f"close to the current threshold. Review the rule's filters instead."}
    avoided = sum(1 for v in appr if v <= cand)
    return {"share": share, "n": len(known), "value": float(f"{cand:.3g}"),
            "text": f"{share:.0%} of {len(known)} closed alerts needed no action. Raising the threshold to "
                    f"{cand:.3g} would have avoided {avoided} of {len(appr)} of them and kept all {len(act)} "
                    f"that led to action."}


def fatigue_stats(session: Session, days: int = 90, target_per_100: float = 1.0) -> dict:
    now = datetime.now()
    since = now - timedelta(days=days)
    exams = dict(session.execute(select(Study.modality, func.count()).where(Study.study_datetime >= since)
                                 .group_by(Study.modality)).all())
    exams_dev = dict(session.execute(select(Study.device_id, func.count()).where(Study.study_datetime >= since)
                                     .group_by(Study.device_id)).all())
    alerts = session.scalars(select(Alert).join(Study, Alert.study_id == Study.id)
                             .where(Study.study_datetime >= since)).all()
    rules = {r.id: r for r in session.scalars(select(AlertRule))}
    devices = {d.id: d for d in session.scalars(select(Device))}
    per_rule = []
    by_rule: dict[int | None, list[Alert]] = defaultdict(list)
    for a in alerts:
        by_rule[a.rule_id].append(a)
    for rid, al in by_rule.items():
        r = rules.get(rid)
        mod = r.modality if r else (al[0].study.modality if al else "CT")
        closed = [a for a in al if a.status != "open"]
        ack_h = [(a.acknowledged_at - a.created_at).total_seconds() / 3600 for a in closed
                 if a.acknowledged_at and a.created_at]
        oc = defaultdict(int)
        for a in closed:
            oc[a.outcome or "unknown"] += 1
        known = sum(v for k, v in oc.items() if k != "unknown")
        per_rule.append({
            "rule": r, "name": r.name if r else "(deleted rule)", "modality": mod, "severity": r.severity if r else al[0].severity,
            "n": len(al), "leaders": sum(1 for a in al if a.group_id is None),
            "per100": len(al) / exams.get(mod, 0) * 100 if exams.get(mod) else None,
            "open": sum(1 for a in al if a.status == "open"), "snoozed": sum(1 for a in al if is_snoozed(a, now)),
            "outcomes": dict(oc), "appropriate_share": oc["appropriate"] / known if known else None,
            "median_ack_h": statistics.median(ack_h) if ack_h else None,
            "delivery": delivery_for(r) if r else None, "route": route_for(r) if r else None,
            "suggest": suggest_threshold(r, closed) if r else None})
    per_rule.sort(key=lambda x: -(x["per100"] or 0))
    per_dev: dict[int, int] = defaultdict(int)
    for a in alerts:
        per_dev[a.study.device_id] += 1
    scanners = sorted(({"device": devices.get(k), "n": v, "exams": exams_dev.get(k, 0),
                        "per100": v / exams_dev[k] * 100 if exams_dev.get(k) else None} for k, v in per_dev.items()),
                      key=lambda x: -(x["per100"] or 0))
    roles = {}
    for role in ROLES_ROUTABLE:
        mine = [a for a in alerts if role in (a.routed_to or "physicist").split(",")]
        roles[role] = {"n": len(mine), "open": sum(1 for a in mine if a.status == "open" and not is_snoozed(a, now)),
                       "oldest_open_days": max(((now - a.created_at).days for a in mine
                                                if a.status == "open" and a.created_at and not is_snoozed(a, now)),
                                               default=None)}
    # weekly trend of interrupting alerts (warning + critical, group leaders) per 100 exams
    week0 = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    nweeks = max(4, min(26, days // 7))
    weeks = [week0 - timedelta(weeks=nweeks - 1 - i) for i in range(nweeks)]
    ex_w = defaultdict(int)
    for (dt,) in session.execute(select(Study.study_datetime).where(Study.study_datetime >= weeks[0])):
        ex_w[(dt - weeks[0]).days // 7] += 1
    al_w = defaultdict(int)
    for a in alerts:
        i = (a.study.study_datetime - weeks[0]).days // 7
        if 0 <= i < nweeks and a.group_id is None and a.severity in ("warning", "critical"):
            al_w[i] += 1
    trend = {"labels": [w.strftime("%Y-%m-%d") for w in weeks],
             "per100": [round(al_w[i] / ex_w[i] * 100, 2) if ex_w[i] else None for i in range(nweeks)],
             "n": [al_w[i] for i in range(nweeks)], "exams": [ex_w[i] for i in range(nweeks)]}
    total_ex = sum(exams.values())
    interrupting = [a for a in alerts if a.group_id is None and a.severity in ("warning", "critical")]
    closed_all = [a for a in alerts if a.status != "open" and a.outcome]
    return {"days": days, "exams": exams, "total_exams": total_ex, "n": len(alerts),
            "grouped_away": sum(1 for a in alerts if a.group_id is not None),
            "interrupting_per100": len(interrupting) / total_ex * 100 if total_ex else None,
            "target_per100": target_per_100,
            "actionable_share": (sum(1 for a in closed_all if a.outcome == "action") / len(closed_all)) if closed_all else None,
            "rules": per_rule, "scanners": scanners, "roles": roles, "trend": trend,
            "suggestions": [x for x in per_rule if x["suggest"] and x["suggest"].get("value")]}


def backfill(session: Session) -> int:
    """Give alerts created before v0.13 a route and delivery tier (grouping is not applied retroactively)."""
    n = 0
    for a in session.scalars(select(Alert).where(Alert.delivery.is_(None))):
        if a.rule is not None:
            a.routed_to, a.delivery = route_for(a.rule), delivery_for(a.rule)
        else:
            a.routed_to, a.delivery = "physicist", DELIVERY_BY_SEVERITY.get(a.severity, "digest")
        a.digested_at = a.digested_at or a.created_at  # old alerts are not re-sent in the first digest
        n += 1
    return n
