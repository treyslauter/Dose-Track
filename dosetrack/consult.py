"""Remote consulting (v0.17, One Physics edition).

A consulting physicist monitors several hospitals without opening any of them to the internet:

1. **Consultant role over the hospital's own remote access.** The hospital gives the consultant a VPN or virtual
   desktop login and a DoseTrack account in the ``consultant`` role (local account, or AD group
   DOSETRACK_LDAP_GROUP_CONSULTANT). Consultants can do everything a physicist can, except administration. On top
   of the normal sign-in rules: the account can carry an end date, it can be limited to the VPN address pool
   (DOSETRACK_CONSULTANT_NETWORKS), it is signed out after a shorter idle time, and every page it opens is written
   to the audit log. ``/consult`` is the consultant's home: every hospital on this server on one page.

2. **Opt-in de-identified digest.** Off until a hospital administrator turns it on in the app. Daily or weekly, by
   e-mail through the hospital's own mail relay (this server still makes no internet connection). It carries counts,
   trends and alert reference numbers only: no names, IDs, accession numbers, ages or dates finer than the period.
   Every digest is stored word for word with its SHA-256, so the hospital can see exactly what left the building.
   The reference numbers only mean something to someone signed in to this server over the VPN.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from .config import get_settings
from .models import Alert, AppSetting, ConsultDigest, Device, FleetSignal, SkinFollowup, Study, User

log = logging.getLogger(__name__)

CONSULTANT = "consultant"
SEV_ORDER = {"critical": 0, "warning": 1, "notice": 2}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
DIGEST_KEY = "consult_digest"
DIGEST_DEFAULTS = {
    "enabled": False,  # opt-in: nothing is sent until an administrator turns it on
    "frequency": "weekly",  # daily | weekly
    "weekday": 0,  # weekly digests: 0 = Monday
    "hour": 7,  # local hour
    "recipients": "",  # comma-separated e-mail addresses
    "pseudonymise_scanners": False,  # "CT A", "XA B" instead of the scanner names
    "max_items": 10,  # alert reference lines listed (most severe first); 0 = counts only
    "link_base": "",  # address of this server as seen over the VPN (default DOSETRACK_BASE_URL)
}


# ------------------------------------------------------------------------------------------ access rules


def _networks(spec: str) -> list:
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            log.warning("Ignoring bad network %r", part)
    return out


def client_ip(request) -> str:
    """The browser's address. X-Forwarded-For is only believed from DOSETRACK_TRUSTED_PROXIES (uvicorn already
    handles a proxy on 127.0.0.1)."""
    host = request.client.host if request.client else ""
    trusted = _networks(get_settings().trusted_proxies)
    if trusted and _in(host, trusted):
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        for h in reversed(hops):  # nearest hop first; skip our own proxies
            if not _in(h, trusted):
                return h
    return host


def _in(ip: str, nets: list) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(a in n for n in nets)


def access_problem(user: User, ip: str | None, now: datetime | None = None) -> str | None:
    """Why this account may not be used now from this address, or None. Applies the end date to every account and
    the network limit to consultants."""
    now = now or datetime.now()
    if user.access_expires and user.access_expires <= now:
        return f"This account's access ended on {user.access_expires:%Y-%m-%d}. Ask the hospital's administrator."
    if user.role == CONSULTANT:
        nets = _networks(get_settings().consultant_networks)
        if nets and not _in(ip or "", nets):
            return "Consultant accounts can only be used through the hospital's remote access (VPN)."
    return None


def idle_minutes(user: User) -> int:
    s = get_settings()
    if user.role == CONSULTANT and s.consultant_idle_timeout_min:
        return min(s.consultant_idle_timeout_min, s.session_idle_timeout_min or s.consultant_idle_timeout_min)
    return s.session_idle_timeout_min


# ------------------------------------------------------------------------------------------ site overview


def _site_of(devices: dict[int, Device], device_id: int | None) -> str:
    d = devices.get(device_id)
    return ((d.institution or "").strip() if d else "") or "Site not set"


def overview(db: Session, days: int = 7, now: datetime | None = None, by: str = "exam") -> dict:
    """One row per hospital on this server (Institution Name of each scanner), plus a total row.

    New alerts are counted by exam date (by="exam", the overview page: stable when old reports are re-read or
    arrive late) or by when the alert was raised (by="raised", the digest: nothing that arrived late is missed)."""
    from . import surveys
    from .followup import next_due

    now = now or datetime.now()
    t0 = now - timedelta(days=days)
    prev0 = t0 - timedelta(days=days)
    devices = {d.id: d for d in db.scalars(select(Device))}
    rows: dict[str, dict] = defaultdict(lambda: {
        "exams_ct": 0, "exams_fl": 0, "exams_prev": 0, "alerts": 0, "alerts_prev": 0, "critical_new": 0,
        "open_critical": 0, "open_warning": 0, "open_notice": 0, "oldest_open_days": None,
        "kar_5gy": 0, "followups_due": 0, "followups_overdue": 0, "drift_open": 0, "surveys_overdue": 0,
        "scanners": 0})

    for d in devices.values():
        if d.category in ("CT", "XA") and getattr(d, "active", True):
            rows[_site_of(devices, d.id)]["scanners"] += 1

    for dev_id, mod, kar, when in db.execute(
            select(Study.device_id, Study.modality, Study.rp_dose_total_gy, Study.study_datetime)
            .where(Study.study_datetime >= prev0, Study.study_datetime < now)):
        r = rows[_site_of(devices, dev_id)]
        if when < t0:
            r["exams_prev"] += 1
            continue
        if mod == "CT":
            r["exams_ct"] += 1
        else:
            r["exams_fl"] += 1
        if (kar or 0) >= 5:
            r["kar_5gy"] += 1

    when_col = Alert.created_at if by == "raised" else Study.study_datetime
    for a, dev_id, when, exam_dt in db.execute(
            select(Alert, Study.device_id, when_col, Study.study_datetime).join(Study)
            .where(Alert.group_id.is_(None), (when_col >= prev0) | (Alert.status == "open"))):
        r = rows[_site_of(devices, dev_id)]
        if when and t0 <= when < now + timedelta(minutes=1):
            r["alerts"] += 1
            r["critical_new"] += a.severity == "critical"
        elif when and prev0 <= when < t0:
            r["alerts_prev"] += 1
        if a.status == "open" and not (a.snoozed_until and a.snoozed_until > now):
            key = f"open_{a.severity}" if a.severity in SEV_ORDER else "open_notice"
            r[key] += 1
            age = (now - exam_dt).days if exam_dt else 0  # days since the exam
            r["oldest_open_days"] = max(r["oldest_open_days"] or 0, age)

    for f in db.scalars(select(SkinFollowup).options(joinedload(SkinFollowup.study))
                        .where(SkinFollowup.status == "open")):
        nd = next_due(f)
        if nd is None or not f.study:
            continue
        r = rows[_site_of(devices, f.study.device_id)]
        if nd < now.date():
            r["followups_overdue"] += 1
        elif (nd - now.date()).days <= 7:
            r["followups_due"] += 1

    for (dev_id,) in db.execute(select(FleetSignal.device_id).where(FleetSignal.status == "open")):
        rows[_site_of(devices, dev_id)]["drift_open"] += 1

    for u in surveys.unit_status(db, today=now.date()):
        if u["due"] == "overdue":
            rows[_site_of(devices, u["device"].id)]["surveys_overdue"] += 1

    def finish(name: str, r: dict) -> dict:
        n = r["exams_ct"] + r["exams_fl"]
        r["exams"] = n
        r["per100"] = round(100 * r["alerts"] / n, 1) if n else None
        r["per100_prev"] = round(100 * r["alerts_prev"] / r["exams_prev"], 1) if r["exams_prev"] else None
        r["attention"] = (r["open_critical"] * 3 + r["followups_overdue"] * 3 + r["open_warning"]
                          + r["drift_open"] + r["surveys_overdue"])
        r["site"] = name
        return r

    out = [finish(k, v) for k, v in rows.items()]
    out.sort(key=lambda r: (-r["attention"], r["site"].lower()))
    total = defaultdict(int)
    for r in out:
        for k, v in r.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool) and k not in ("per100", "per100_prev",
                                                                                     "oldest_open_days"):
                total[k] += v
    total = finish("All sites", dict(total) | {"oldest_open_days": max(
        [r["oldest_open_days"] for r in out if r["oldest_open_days"] is not None], default=None)})
    return {"rows": out, "total": total, "days": days, "from": t0, "to": now}


def weekly_trend(db: Session, weeks: int = 12, today: date | None = None) -> dict:
    """Alerts per 100 exams per hospital per week (Monday start), for the overview chart."""
    today = today or date.today()
    w0 = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    t0 = datetime.combine(w0, datetime.min.time())
    devices = {d.id: d for d in db.scalars(select(Device))}
    labels = [(w0 + timedelta(weeks=i)) for i in range(weeks)]
    ex = defaultdict(lambda: [0] * weeks)
    al = defaultdict(lambda: [0] * weeks)
    for dev_id, when in db.execute(select(Study.device_id, Study.study_datetime).where(Study.study_datetime >= t0)):
        i = (when.date() - w0).days // 7
        if 0 <= i < weeks:
            ex[_site_of(devices, dev_id)][i] += 1
    for dev_id, when in db.execute(select(Study.device_id, Study.study_datetime).join(Alert, Alert.study_id == Study.id)
                                   .where(Study.study_datetime >= t0, Alert.group_id.is_(None))):
        i = (when.date() - w0).days // 7
        if 0 <= i < weeks:
            al[_site_of(devices, dev_id)][i] += 1
    series = []
    for site in sorted(ex.keys() | al.keys(), key=str.lower):
        series.append({"site": site, "exams": ex[site], "alerts": al[site],
                       "per100": [round(100 * a / e, 1) if e else None for a, e in zip(al[site], ex[site])]})
    return {"weeks": [w.isoformat() for w in labels], "series": series}


# ------------------------------------------------------------------------------------------ digest


def digest_config(db: Session) -> dict:
    row = db.get(AppSetting, DIGEST_KEY)
    cfg = dict(DIGEST_DEFAULTS)
    if row and row.value:
        try:
            cfg.update({k: v for k, v in json.loads(row.value).items() if k in DIGEST_DEFAULTS})
        except ValueError:
            pass
    return cfg


def save_digest_config(db: Session, cfg: dict, by: str) -> dict:
    clean = dict(DIGEST_DEFAULTS)
    clean["enabled"] = bool(cfg.get("enabled"))
    clean["frequency"] = "daily" if cfg.get("frequency") == "daily" else "weekly"
    clean["weekday"] = min(max(int(cfg.get("weekday") or 0), 0), 6)
    clean["hour"] = min(max(int(cfg.get("hour") if cfg.get("hour") not in (None, "") else 7), 0), 23)
    addrs = [a.strip() for a in str(cfg.get("recipients") or "").replace(";", ",").split(",") if a.strip()]
    bad = [a for a in addrs if "@" not in a or " " in a]
    if bad:
        raise ValueError(f"Not an e-mail address: {', '.join(bad)}")
    clean["recipients"] = ", ".join(addrs)
    clean["pseudonymise_scanners"] = bool(cfg.get("pseudonymise_scanners"))
    clean["max_items"] = min(max(int(cfg.get("max_items") or 0), 0), 50)
    link = str(cfg.get("link_base") or "").strip()
    if link and not link.startswith(("http://", "https://")):
        raise ValueError("The server address must start with https:// (or http://)")
    clean["link_base"] = link
    row = db.get(AppSetting, DIGEST_KEY) or AppSetting(key=DIGEST_KEY)
    row.value, row.updated_by, row.updated_at = json.dumps(clean), by, datetime.now().replace(microsecond=0)
    db.merge(row)
    return clean


def period_for(cfg: dict, now: datetime | None = None, exact: bool = False) -> tuple[datetime, datetime]:
    """Scheduled digests run on the hour, so consecutive periods join up; a manual one ends now."""
    now = (now or datetime.now()).replace(microsecond=0)
    if not exact:
        now = now.replace(minute=0, second=0)
    return now - timedelta(days=1 if cfg["frequency"] == "daily" else 7), now


def build_digest(db: Session, cfg: dict, now: datetime | None = None, exact: bool = False) -> tuple[str, str]:
    """(subject, body) of the de-identified digest. Only counts, trends, rule names, dose values and alert
    reference numbers; no patient or staff details and no dates finer than the period."""
    from . import health
    from .deid import Scrubber, site_key

    now = now or datetime.now()
    t0, t1 = period_for(cfg, now, exact)
    days = (t1 - t0).days
    ov = overview(db, days=days, now=t1, by="raised")
    s = get_settings()
    link = (cfg.get("link_base") or s.base_url).rstrip("/")
    devices = {d.id: d for d in db.scalars(select(Device))}
    names: dict[int, str] = {}

    def scanner(dev_id: int | None) -> str:
        d = devices.get(dev_id)
        if not d:
            return "?"
        if not cfg.get("pseudonymise_scanners"):
            return d.label
        if dev_id not in names:
            n = sum(1 for k in names if devices[k].category == d.category)
            names[dev_id] = f"{d.category} {chr(65 + n) if n < 26 else n + 1}"
        return names[dev_id]

    sc = Scrubber(key=site_key(), shift_days=0).load_from_db(db)  # belt and braces on rule-written titles

    def clean(text: str) -> str:
        return sc.text(text or "").replace("\n", " ")[:120]

    period = "24 hours" if days == 1 else f"{days} days"
    lines = [
        f"{'Daily' if days == 1 else 'Weekly'} dose monitoring digest for the consulting physicist, last {period}.",
        "De-identified: no patient names, IDs, accession numbers, ages or exact dates. Reference numbers (#) open",
        f"the alert only for someone signed in to the hospital's server over its VPN: {link}/consult",
        "",
    ]
    tot = ov["total"]
    trend = ""
    if tot["per100"] is not None and tot["per100_prev"] is not None:
        diff = tot["per100"] - tot["per100_prev"]
        trend = f" ({'up' if diff > 0 else 'down' if diff < 0 else 'no change'} from {tot['per100_prev']} the period before)"
    lines += [
        "ALL SITES",
        f"  Exams: {tot['exams']} ({tot['exams_ct']} CT, {tot['exams_fl']} fluoroscopy/IR)",
        f"  New alerts: {tot['alerts']} ({tot['critical_new']} critical), "
        f"{tot['per100'] if tot['per100'] is not None else '-'} per 100 exams{trend}",
        f"  Open now: {tot['open_critical']} critical, {tot['open_warning']} warning, {tot['open_notice']} notice"
        + (f"; oldest {tot['oldest_open_days']} days" if tot["oldest_open_days"] else ""),
        f"  Fluoroscopy reference air kerma >= 5 Gy: {tot['kar_5gy']}",
        f"  Skin follow-ups: {tot['followups_overdue']} overdue, {tot['followups_due']} due within 7 days",
        f"  CT protocol drift signals open: {tot['drift_open']} · physics surveys overdue: {tot['surveys_overdue']}",
        "",
    ]
    if len(ov["rows"]) > 1:
        lines.append("BY SITE (most needing attention first)")
        for r in ov["rows"]:
            lines.append(f"  {r['site']}: {_n(r['exams'], 'exam')}, {_n(r['alerts'], 'new alert')} "
                         f"({r['per100'] if r['per100'] is not None else '-'}/100), open {r['open_critical']} critical / "
                         f"{r['open_warning']} warning, follow-ups overdue {r['followups_overdue']}, "
                         f"drift {r['drift_open']}, surveys overdue {r['surveys_overdue']}")
        lines.append("")

    n_items = int(cfg.get("max_items") or 0)
    if n_items:
        q = (select(Alert, Study.device_id).join(Study).options(joinedload(Alert.rule))
             .where(Alert.group_id.is_(None), Alert.created_at >= t0, Alert.created_at < t1))
        items = sorted(db.execute(q).all(), key=lambda x: (SEV_ORDER.get(x[0].severity, 3), -(x[0].id)))
        if items:
            lines.append(f"NEW ALERTS (most severe first, {min(n_items, len(items))} of {len(items)})")
            for a, dev_id in items[:n_items]:
                lines.append(f"  #{a.id} {a.severity.upper():8} {clean(a.title)} · {scanner(dev_id)} · "
                             f"{_site_of(devices, dev_id)} · {a.status} · {link}/alerts/{a.id}")
            lines.append("")

    probs = health.problems(db)
    lines.append("SERVER HEALTH: " + (", ".join(f"{h.name} {h.status}" for h in probs) if probs else "all checks OK"))
    lines += ["", f"Sent by {_brand()} at the hospital's request. The hospital can switch this digest off, and sees every",
              "copy sent, in the account menu under Consultant access."]
    worst = "CRITICAL " if tot["open_critical"] or tot["critical_new"] else ""
    subject = (f"[{_brand()}] {worst}{'Daily' if days == 1 else 'Weekly'} digest: {tot['alerts']} new alerts, "
               f"{tot['open_critical']} critical open")
    return subject, "\n".join(lines)


def _n(k: int, word: str) -> str:
    return f"{k} {word}{'' if k == 1 else 's'}"


def _brand() -> str:
    from . import BRAND_NAME

    return get_settings().brand_name or BRAND_NAME


def _send_mail(recipients: str, subject: str, body: str) -> str | None:
    """Through the hospital's own SMTP relay (DOSETRACK_SMTP_*). Returns an error message or None."""
    import smtplib
    from email.message import EmailMessage

    s = get_settings()
    if not s.smtp_host:
        return "No mail relay configured (DOSETRACK_SMTP_HOST)"
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, s.smtp_from, recipients
        msg.set_content(body)
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
        return None
    except Exception as e:  # pragma: no cover - network
        log.exception("Consultant digest e-mail failed")
        return f"{type(e).__name__}: {e}"[:300]


def send_digest(db: Session, trigger: str = "schedule", now: datetime | None = None) -> ConsultDigest:
    """Build, store and send one digest. Refuses unless the digest is switched on and allowed by IT."""
    from .auth import audit

    cfg = digest_config(db)
    if not get_settings().consult_digest_allowed:
        raise PermissionError("The consultant digest is switched off by IT (DOSETRACK_CONSULT_DIGEST_ALLOWED=false)")
    if not cfg["enabled"]:
        raise PermissionError("The consultant digest is not switched on")
    if not cfg["recipients"]:
        raise PermissionError("No recipients set")
    now = now or datetime.now()
    exact = trigger != "schedule"
    t0, t1 = period_for(cfg, now, exact)
    subject, body = build_digest(db, cfg, now, exact)
    err = _send_mail(cfg["recipients"], subject, body)
    rec = ConsultDigest(period_from=t0, period_to=t1, trigger=trigger, recipients=cfg["recipients"], subject=subject,
                        body=body, sha256=hashlib.sha256(body.encode()).hexdigest(), sent=err is None, error=err)
    db.add(rec)
    db.flush()
    audit(db, trigger.split(":", 1)[1] if ":" in trigger else "scheduler", "consult_digest",
          str(rec.id), f"{'sent' if err is None else 'failed'} to {cfg['recipients']}")
    return rec


def is_due(cfg: dict, now: datetime, last: datetime | None) -> bool:
    if not cfg["enabled"] or now.hour != cfg["hour"]:
        return False
    if cfg["frequency"] == "weekly" and now.weekday() != cfg["weekday"]:
        return False
    return last is None or last.date() != now.date()


def start_digest_scheduler():
    """Background thread: checks every 5 minutes whether a digest is due (it is off until switched on)."""
    import threading
    import time

    from .db import session_scope

    every = get_settings().consult_digest_check_minutes
    if every <= 0:
        return None

    def loop():
        while True:
            try:
                with session_scope() as db:
                    cfg = digest_config(db)
                    if cfg["enabled"] and get_settings().consult_digest_allowed:
                        last = db.scalar(select(func.max(ConsultDigest.created_at))
                                         .where(ConsultDigest.trigger == "schedule"))
                        if is_due(cfg, datetime.now(), last):
                            send_digest(db, "schedule")
            except Exception:
                log.exception("Consultant digest scheduler failed")
            time.sleep(every * 60)

    t = threading.Thread(target=loop, daemon=True, name="consult-digest")
    t.start()
    return t
