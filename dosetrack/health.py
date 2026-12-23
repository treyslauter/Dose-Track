"""Health checks that run on site, so most problems are found locally before anyone outside is needed.

Each check returns ok | warn | fail | off. The background checker (DOSETRACK_HEALTH_CHECK_MINUTES) stores the
latest result per check; when a check gets worse it e-mails the internal relay (no patient data) and a
banner appears for physicists and admins until it recovers.
"""

from __future__ import annotations

import logging
import shutil
import socket
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from . import __version__
from .config import get_settings
from .models import Device, HealthState, PacsQuery, ReceivedObject, SelfTestRun, Study

log = logging.getLogger(__name__)
IN_SERVER = False  # set by the web server at start-up; background jobs are only expected there
ORDER = {"ok": 0, "off": 0, "warn": 1, "fail": 2}
LABELS = {
    "database": "Database", "disk": "Disk space", "receiver": "DICOM receiver", "scanner_data": "Scanner data", "dose_screens": "Dose screens (OCR)", "ingest": "Dose report parsing",
    "scanners": "Scanners sending reports", "pacs": "PACS reconciliation", "backup": "Backups",
    "certificates": "Certificates", "airgap": "Air-gapped mode", "selftest": "Self-test",
    "mail": "Internal mail relay", "ldap": "Directory (LDAP)", "jobs": "Background jobs",
}


def _r(name, status, detail):
    return {"name": name, "label": LABELS.get(name, name), "status": status, "detail": detail}


def _port_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_database(db: Session):
    try:
        db.execute(text("SELECT 1"))
        if db.get_bind().dialect.name == "sqlite":
            res = db.execute(text("PRAGMA quick_check")).scalar()
            if res != "ok":
                return _r("database", "fail", f"SQLite integrity check: {res}")
        n = db.scalar(select(func.count()).select_from(Study))
        return _r("database", "ok", f"{db.get_bind().dialect.name}, {n:,} studies")
    except Exception as e:
        return _r("database", "fail", f"{type(e).__name__}: {e}")


def check_disk():
    s = get_settings()
    p = Path(s.data_dir)
    p.mkdir(parents=True, exist_ok=True)
    u = shutil.disk_usage(p)
    pct = u.free / u.total * 100
    gb = u.free / 1e9
    detail = f"{gb:,.1f} GB free ({pct:.0f} %) on the data disk"
    if pct < 5 or gb < 1:
        return _r("disk", "fail", detail)
    if pct < s.disk_warn_percent:
        return _r("disk", "warn", detail)
    return _r("disk", "ok", detail)


def check_receiver(db: Session):
    s = get_settings()
    ports = ([s.scp_port] if s.scp_plain_enabled else []) + ([s.scp_tls_port] if s.scp_tls_enabled else [])
    listening = [p for p in ports if _port_open("127.0.0.1", p, 1.0)]
    last = db.scalar(select(func.max(ReceivedObject.received_at)).where(ReceivedObject.source.like("scp:%")))
    today = db.scalar(select(func.count()).select_from(ReceivedObject).where(
        ReceivedObject.received_at >= datetime.combine(datetime.now().date(), datetime.min.time())))
    when = f"last report received over DICOM {last:%Y-%m-%d %H:%M}" if last else "nothing received over DICOM yet"
    if not listening:
        return _r("receiver", "warn", f"Not listening on port {', '.join(map(str, ports)) or '(none enabled)'} "
                  f"on this server (start with `dosetrack serve --with-scp` or `dosetrack scp`); {when}")
    return _r("receiver", "ok", f"Listening on {', '.join(map(str, listening))}; {today} objects today; {when}")


def check_ingest(db: Session):
    since = datetime.now() - timedelta(hours=24)
    rows = dict(db.execute(select(ReceivedObject.status, func.count()).where(ReceivedObject.received_at >= since)
                           .group_by(ReceivedObject.status)).all())
    total, err = sum(rows.values()), rows.get("error", 0)
    if not total:
        return _r("ingest", "ok", "No objects in the last 24 h")
    detail = f"{err} of {total} objects in the last 24 h could not be read" if err else \
        f"{total} objects in the last 24 h, all read"
    if err and err / total > 0.2:
        return _r("ingest", "fail", detail + " (see the ingest log; include them in a diagnostic bundle)")
    return _r("ingest", "warn" if err else "ok", detail)


def silent_scanners(db: Session, now: datetime | None = None) -> list[dict]:
    """Active scanners that normally send reports every day or two but have sent none for a while."""
    s = get_settings()
    now = now or datetime.now()
    since = now - timedelta(days=30)
    out = []
    for dev, n, last in db.execute(
            select(Device, func.count(Study.id), func.max(Study.created_at)).join(Study, Study.device_id == Device.id)
            .where(Device.active.is_(True), Study.created_at >= since).group_by(Device.id)):
        if n < 10:  # too few exams to expect daily reports
            continue
        typical_gap_h = 30 * 24 / n
        limit = max(s.silent_scanner_hours, 4 * typical_gap_h)
        quiet = (now - last).total_seconds() / 3600
        if quiet > limit:
            out.append({"device": dev.label, "hours": round(quiet), "per_day": round(n / 30, 1)})
    return out


def check_scanners(db: Session):
    quiet = silent_scanners(db)
    if not quiet:
        return _r("scanners", "ok", "Every busy scanner sent reports recently")
    return _r("scanners", "warn", "No reports for a while: " + "; ".join(
        f"{q['device']} ({q['hours']} h; usually {q['per_day']}/day)" for q in quiet)
        + ". Check the scanner's or PACS forward rule.")


def check_scanner_data(db: Session):
    """v0.15: every scanner sends the values DoseTrack needs, and recent values look plausible."""
    from .coverage import health_problem

    since = datetime.now() - timedelta(days=7)
    flagged = [st for st in db.scalars(select(Study).where(Study.created_at >= since, Study.data_issues.is_not(None)))
               if st.data_issues]
    prob = health_problem(db)
    parts = []
    if prob:
        parts.append("Missing values: " + prob[1])
    if flagged:
        parts.append(f"{len(flagged)} studies in the last 7 days with implausible values or unknown units")
    if not parts:
        return _r("scanner_data", "ok", "Every scanner sends the values DoseTrack needs; no implausible values in 7 days")
    return _r("scanner_data", "warn", "; ".join(parts) + ". See System > Scanner data.")


def check_pacs(db: Session, deep: bool = False):
    s = get_settings()
    if not (s.pacs_ae_title and s.pacs_host):
        return _r("pacs", "off", "Not configured")
    last = db.scalars(select(PacsQuery).order_by(PacsQuery.id.desc()).limit(1)).first()
    parts, status = [], "ok"
    if deep:
        try:
            from .pacs import echo

            ok = echo()
            parts.append("C-ECHO OK" if ok else "C-ECHO refused")
            status = "ok" if ok else "fail"
        except Exception as e:
            parts.append(f"C-ECHO failed: {e}")
            status = "fail"
    if last is None:
        parts.append("no query has run yet")
        status = max(status, "warn", key=ORDER.get)
    else:
        parts.append(f"last run {last.started_at:%Y-%m-%d %H:%M}: {last.status}"
                     + (f", {last.objects_retrieved} retrieved" if last.status == "ok" else f" ({last.detail})"))
        if last.status == "error":
            status = max(status, "warn", key=ORDER.get)
        if s.pacs_enabled and s.pacs_poll_minutes and last.started_at < datetime.now() - timedelta(
                minutes=3 * s.pacs_poll_minutes):
            parts.append("the scheduled query has not run for 3 cycles")
            status = max(status, "warn", key=ORDER.get)
    return _r("pacs", status, "; ".join(parts))


def check_backup(db: Session):
    s = get_settings()
    d = s.backup_path
    files = sorted(d.glob("dosetrack-*.db*"), key=lambda p: p.stat().st_mtime) if d.is_dir() else []
    is_sqlite = db.get_bind().dialect.name == "sqlite"
    if not files:
        if not is_sqlite:
            return _r("backup", "off", "PostgreSQL: back up with your database tooling (pg_dump / pgBackRest)")
        return _r("backup", "warn", f"No backup in {d}. Schedule `dosetrack backup` nightly (see the deployment guide)")
    newest = files[-1]
    age_h = (time.time() - newest.stat().st_mtime) / 3600
    detail = f"Newest {newest.name}, {age_h:.0f} h old, {newest.stat().st_size / 1e6:,.1f} MB; {len(files)} kept"
    return _r("backup", "warn" if age_h > s.backup_max_age_hours else "ok", detail)


def _cert_expiry(path: str) -> datetime | None:
    from cryptography import x509

    data = Path(path).read_bytes()
    cert = x509.load_pem_x509_certificate(data) if b"BEGIN" in data else x509.load_der_x509_certificate(data)
    try:
        return cert.not_valid_after_utc.replace(tzinfo=None)
    except AttributeError:  # cryptography < 42
        return cert.not_valid_after


def check_certificates():
    s = get_settings()
    certs = [("DICOM-TLS", s.scp_tls_cert)] if s.scp_tls_enabled or s.pacs_tls else []
    if s.ldap_ca_file:
        certs.append(("LDAP CA", s.ldap_ca_file))
    if not certs:
        return _r("certificates", "off", "No TLS certificates configured")
    parts, status = [], "ok"
    for label, path in certs:
        if not path:
            parts.append(f"{label}: not set")
            status = max(status, "warn", key=ORDER.get)
            continue
        try:
            exp = _cert_expiry(path)
            days = (exp - datetime.utcnow()).days
            parts.append(f"{label} expires {exp:%Y-%m-%d} ({days} days)")
            if days < 0:
                status = "fail"
            elif days < 30:
                status = max(status, "warn", key=ORDER.get)
        except Exception as e:
            parts.append(f"{label}: cannot read {path} ({type(e).__name__})")
            status = max(status, "warn", key=ORDER.get)
    return _r("certificates", status, "; ".join(parts))


def configured_hosts() -> list[tuple[str, str]]:
    s = get_settings()
    out = []
    if s.pacs_host:
        out.append(("PACS", s.pacs_host))
    if s.ldap_enabled and s.ldap_url:
        out.append(("LDAP", urlparse(s.ldap_url).hostname or ""))
    if s.smtp_host:
        out.append(("Mail relay", s.smtp_host))
    if s.webhook_url:
        out.append(("Webhook", urlparse(s.webhook_url).hostname or ""))
    return out


def check_airgap():
    from . import egress

    s = get_settings()
    st = egress.status()
    if not s.airgap:
        return _r("airgap", "warn", "Off: outbound connections to any address are allowed (DOSETRACK_AIRGAP=false)")
    if not st["installed"]:
        return _r("airgap", "warn", "On, but the guard is not active in this process")
    parts, status = ["On: only internal addresses can be reached"], "ok"
    ext = []
    for label, host in configured_hosts():
        hs, addrs = egress.host_status(host)
        if hs == "external":
            ext.append(f"{label} {host} ({', '.join(addrs[:2])})")
    if ext:
        parts.append("these configured services resolve to external addresses and will be blocked: " + "; ".join(ext)
                     + ". Use an internal relay, or list them in DOSETRACK_EGRESS_ALLOW")
        status = "warn"
    if st["blocked_total"]:
        last = st["recent"][0]
        parts.append(f"{st['blocked_total']} outbound attempt(s) blocked since start-up, latest {last['dest']} "
                     f"at {last['at']} from {last['caller'] or 'unknown'}")
        status = "warn"
    if s.egress_allow:
        parts.append(f"also allowed: {s.egress_allow}")
    return _r("airgap", status, "; ".join(parts))


def check_selftest(db: Session):
    run = db.scalars(select(SelfTestRun).where(SelfTestRun.version == __version__)
                     .order_by(SelfTestRun.id.desc()).limit(1)).first()
    if run is None:
        return _r("selftest", "warn", f"Not run yet for version {__version__} (System → Health → Run self-test)")
    bad = [r["name"] for r in run.results if not r["ok"]]
    if bad:
        return _r("selftest", "fail", f"{len(bad)} of {len(run.results)} steps failed on {run.started_at:%Y-%m-%d %H:%M}: "
                  + ", ".join(bad))
    return _r("selftest", "ok", f"All {len(run.results)} steps passed on {run.started_at:%Y-%m-%d %H:%M} "
              f"(version {run.version})")


def check_mail():
    s = get_settings()
    if not s.smtp_host:
        return _r("mail", "off", "Not configured: health and dose alerts only show on screen")
    ok = _port_open(s.smtp_host, s.smtp_port)
    return _r("mail", "ok" if ok else "fail", f"{s.smtp_host}:{s.smtp_port} " + ("reachable" if ok else "not reachable"))


def check_ldap():
    s = get_settings()
    if not (s.ldap_enabled and s.ldap_url):
        return _r("ldap", "off", "Local accounts only")
    u = urlparse(s.ldap_url)
    port = u.port or (636 if u.scheme == "ldaps" else 389)
    ok = _port_open(u.hostname or "", port)
    return _r("ldap", "ok" if ok else "fail", f"{u.hostname}:{port} " + ("reachable" if ok else "not reachable"))


def check_jobs():
    s = get_settings()
    if not IN_SERVER:
        return _r("jobs", "off", "Checked only inside the running DoseTrack server")
    names = {t.name for t in threading.enumerate()}
    want = []
    if s.drift_check_hours > 0:
        want.append("drift-checker")
    if s.health_check_minutes > 0:
        want.append("health-checker")
    if s.fallback_sweep_minutes > 0 and (s.image_dose_fallback or s.dose_screens):
        want.append("fallback-sweeper")
    missing = [w for w in want if w not in names]
    if missing:
        return _r("jobs", "warn", "Not running in this process: " + ", ".join(missing))
    return _r("jobs", "ok", "Running: " + (", ".join(want) or "none configured"))


def check_dose_screens(db: Session):
    """v0.16: dose screens need the local OCR engine, and templates / reviews from a physicist."""
    from . import screenocr

    s = get_settings()
    if not s.dose_screens:
        return _r("dose_screens", "off", "Dose screens turned off")
    c = screenocr.counts(db)
    waiting = c.get("needs_template", 0) + c.get("needs_review", 0)
    if not screenocr.tesseract_path():
        st = "warn" if c else "off"
        return _r("dose_screens", st, "Tesseract OCR not installed (apt install tesseract-ocr); "
                  f"{sum(c.values())} dose screen(s) received")
    if waiting:
        return _r("dose_screens", "warn", f"{c.get('needs_template', 0)} need a template, "
                  f"{c.get('needs_review', 0)} need review, {c.get('read', 0)} read and unconfirmed")
    return _r("dose_screens", "ok", f"{c.get('read', 0)} read and unconfirmed, {c.get('confirmed', 0)} confirmed")


def run_checks(db: Session, deep: bool = False) -> list[dict]:
    checks = [lambda: check_database(db), check_disk, lambda: check_receiver(db), lambda: check_ingest(db),
              lambda: check_scanners(db), lambda: check_scanner_data(db),
              lambda: check_dose_screens(db), lambda: check_pacs(db, deep), lambda: check_backup(db), check_certificates,
              check_airgap, lambda: check_selftest(db), check_mail, check_ldap, check_jobs]
    out = []
    for c in checks:
        try:
            out.append(c())
        except Exception as e:  # a broken check must never hide the others
            log.exception("Health check failed")
            out.append(_r(getattr(c, "__name__", "check"), "warn", f"Check could not run: {type(e).__name__}: {e}"))
    return out


def record(db: Session, results: list[dict], notify: bool = True) -> list[dict]:
    """Store results; return (and e-mail) the checks that got worse since the last run."""
    now = datetime.now()
    worse = []
    for r in results:
        hs = db.get(HealthState, r["name"])
        if hs is None:
            hs = HealthState(name=r["name"], status=r["status"], detail=r["detail"], since=now, checked_at=now,
                             notified=False)
            db.add(hs)
            if ORDER[r["status"]] > 0:
                worse.append(r)
            continue
        if hs.status != r["status"]:
            if ORDER[r["status"]] > ORDER[hs.status]:
                worse.append(r)
            hs.since, hs.notified = now, False
        hs.status, hs.detail, hs.checked_at = r["status"], r["detail"], now
    db.flush()
    if worse and notify:
        from .notify import send_text

        body = "\n".join(f"[{r['status'].upper()}] {r['label']}: {r['detail']}" for r in worse)
        sent = send_text(f"[DoseTrack health] {len(worse)} check(s) need attention",
                         body + f"\n\nOpen {get_settings().base_url.rstrip('/')}/system/health")
        if sent:
            for r in worse:
                db.get(HealthState, r["name"]).notified = True
    return worse


def problems(db: Session) -> list[HealthState]:
    return list(db.scalars(select(HealthState).where(HealthState.status.in_(("warn", "fail")))
                           .order_by(HealthState.status.desc(), HealthState.name)))


def start_health_checker():
    from .db import session_scope

    minutes = get_settings().health_check_minutes
    if minutes <= 0:
        return None

    def loop():
        time.sleep(30)
        while True:
            try:
                with session_scope() as db:
                    record(db, run_checks(db))
            except Exception:
                log.exception("Health check run failed")
            time.sleep(minutes * 60)

    t = threading.Thread(target=loop, daemon=True, name="health-checker")
    t.start()
    return t
