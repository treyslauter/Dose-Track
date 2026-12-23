"""De-identified diagnostic bundle: everything a physicist or developer needs to diagnose a site's problem,
with nothing that identifies a patient, a member of staff or a secret.

The site downloads a zip from System → Health (or `dosetrack diag-bundle`), reviews MANIFEST.json and
README.txt, and sends it by whatever route its policy allows. DoseTrack itself never sends it anywhere.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import platform
import secrets
import sys
import zipfile
from datetime import datetime, timedelta
from importlib import metadata
from pathlib import Path
from urllib.parse import urlparse

from sqlalchemy import func, inspect, select, table
from sqlalchemy.orm import Session

from . import __version__
from .config import get_settings
from .deid import Scrubber, deidentify_dataset

SECRET_WORDS = ("password", "secret", "key")
HOST_FIELDS = ("pacs_host", "smtp_host", "ldap_url", "webhook_url", "base_url", "scp_bind")
DN_FIELDS = ("ldap_bind_dn", "ldap_user_base", "ldap_group_admin", "ldap_group_physicist",
             "ldap_group_technologist", "ldap_group_viewer", "notify_emails", "smtp_user", "smtp_from",
             "facility_name", "facility_department", "physics_contact", "skin_followup_contact")
NEVER = [
    "patient names, IDs, birth dates, accession numbers (replaced by tokens keyed on the database row)",
    "staff names, user names and e-mail addresses (replaced by tokens)",
    "real dates (all dates moved back by the same random number of weeks; not recorded anywhere)",
    "passwords, secret keys, API keys and certificates' private keys",
    "the database file, images, letters, skin dose maps and original dose reports",
    "host names, IP addresses and directory names (unless the site ticks 'include network settings')",
]
ZIP_TIME = (1980, 1, 1, 0, 0, 0)


def _redact_settings(include_network: bool) -> dict:
    s = get_settings()
    out = {}
    for k, v in s.model_dump().items():
        v = str(v) if isinstance(v, Path) else v
        if any(w in k for w in SECRET_WORDS) and k not in ("update_trusted_keys",):
            out[k] = "[set]" if v else "[not set]"
        elif k == "database_url":
            u = urlparse(str(v))
            if not include_network:
                out[k] = f"{u.scheme}://[redacted]"
            else:
                out[k] = str(v).replace(f":{u.password}@", ":[password]@") if u.password else str(v)
        elif (k in HOST_FIELDS or k in DN_FIELDS) and not include_network:
            out[k] = "[set]" if v else "[not set]"
        elif k in ("data_dir", "backup_dir", "scp_tls_cert", "scp_tls_key", "scp_tls_ca", "ldap_ca_file",
                   "update_trusted_keys"):
            out[k] = ("[set] " + Path(str(v)).name) if v else "[not set]"
        else:
            out[k] = v
    return out


def _versions() -> dict:
    pk = {}
    for name in ("fastapi", "uvicorn", "sqlalchemy", "pydicom", "pynetdicom", "numpy", "ldap3", "jinja2",
                 "pydantic", "pydantic-settings", "cryptography", "psycopg"):
        try:
            pk[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pass
    return {"dosetrack": __version__, "python": sys.version.split()[0], "platform": platform.platform(),
            "machine": platform.machine(), "packages": pk}


def _csv(rows: list[list], header: list[str]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return buf.getvalue().encode()


def _db_summary(db: Session, sc: Scrubber) -> dict:
    from .models import Alert, Device, ReceivedObject, Study

    eng = db.get_bind()
    insp = inspect(eng)
    tables = {}
    for t in sorted(insp.get_table_names()):
        try:
            tables[t] = db.execute(select(func.count()).select_from(table(t))).scalar()
        except Exception as e:  # pragma: no cover
            tables[t] = f"error: {type(e).__name__}"
    size = None
    if eng.dialect.name == "sqlite":
        p = Path(str(eng.url.database or ""))
        size = p.stat().st_size if p.exists() else None
    since = datetime.now() - timedelta(days=30)
    ingest_by_day: dict[str, dict] = {}
    day = func.date(ReceivedObject.received_at)
    for d, st, n in db.execute(select(day, ReceivedObject.status, func.count())
                               .where(ReceivedObject.received_at >= since).group_by(day, ReceivedObject.status)):
        ingest_by_day.setdefault(sc.text(str(d)), {})[st] = n
    devices = []
    for dev, n, last in db.execute(select(Device, func.count(Study.id), func.max(Study.created_at))
                                   .outerjoin(Study, Study.device_id == Device.id).group_by(Device.id)):
        devices.append({"device": dev.label, "category": dev.category, "manufacturer": dev.manufacturer,
                        "model": dev.model, "active": dev.active, "studies": n, "last_received": sc.dt(last),
                        "kar_correction": dev.kar_correction, "kap_correction": dev.kap_correction})
    alerts = [{"severity": sev, "status": stt, "title_rule": rule, "count": n} for sev, stt, rule, n in db.execute(
        select(Alert.severity, Alert.status, Alert.metric, func.count()).where(Alert.created_at >= since)
        .group_by(Alert.severity, Alert.status, Alert.metric))]
    return {"dialect": eng.dialect.name, "sqlite_file_bytes": size, "row_counts": tables,
            "ingest_last_30_days": dict(sorted(ingest_by_day.items())), "devices": devices,
            "alerts_last_30_days": alerts}


def build_bundle(db: Session, *, include_network: bool = False, rdsr_errors: bool = True,
                 rdsr_study_ids: list[int] | None = None, max_rdsr: int = 20, log_mb: int = 20,
                 requested_by: str = "") -> tuple[bytes, dict]:
    """Return (zip bytes, manifest)."""
    import pydicom

    from . import egress, health
    from .models import AuditLog, PacsQuery, ReceivedObject, SelfTestRun

    s = get_settings()
    sc = Scrubber().load_from_db(db)
    files: list[tuple[str, bytes, str]] = []

    def add(name, data, desc):
        files.append((name, data if isinstance(data, bytes) else data.encode(), desc))

    def js(obj):
        return json.dumps(obj, indent=2, default=str)

    add("system.json", js(_versions()), "DoseTrack, Python and library versions, operating system")
    add("config.json", js(_redact_settings(include_network)), "Settings with secrets removed"
        + ("" if include_network else " and host names hidden"))
    checks = health.run_checks(db)
    for c in checks:
        c["detail"] = sc.text(c["detail"])
        if not include_network:
            for _, h in health.configured_hosts():
                if h:
                    c["detail"] = c["detail"].replace(h, "[host]")
    add("health.json", js(checks), "Result of every health check at the time of the bundle")
    runs = db.scalars(select(SelfTestRun).order_by(SelfTestRun.id.desc()).limit(10)).all()
    add("selftest.json", js([{"version": r.version, "trigger": sc.text(r.trigger), "passed": r.passed,
                              "started": sc.dt(r.started_at), "duration_s": r.duration_s, "results": r.results}
                             for r in runs]), "Last 10 self-test runs")
    eg = egress.status()
    eg["recent"] = [{**b, "at": sc.text(b["at"])} for b in eg["recent"]]
    if not include_network:
        eg["allow"] = "[set]" if eg["allow"] else "[not set]"
    add("egress.json", js(eg), "Air-gapped mode status and outbound connections it blocked")
    add("database.json", js(_db_summary(db, sc)),
        "Table sizes, objects received per day and status, scanners, alert counts (no patient rows)")

    rows = []
    for r in db.scalars(select(ReceivedObject).order_by(ReceivedObject.id.desc()).limit(2000)):
        rows.append([sc.ref("OBJ", r.id), sc.dt(r.received_at), sc.text(r.source), r.status, r.sop_class_uid,
                     sc.text(r.detail or ""), sc.ref("ST", r.study_id), "yes" if r.path else "no"])
    add("ingest_log.csv", _csv(rows, ["object", "received", "source", "status", "sop_class", "detail", "study",
                                      "archived"]), "Last 2000 received objects (tokens instead of UIDs)")
    rows = [[sc.dt(q.started_at), sc.dt(q.finished_at), q.trigger and sc.text(q.trigger), sc.dt(q.date_from),
             sc.dt(q.date_to), q.studies_found, q.objects_found, q.objects_retrieved, q.status,
             sc.text(q.detail or "")]
            for q in db.scalars(select(PacsQuery).order_by(PacsQuery.id.desc()).limit(200))]
    add("pacs_queries.csv", _csv(rows, ["started", "finished", "trigger", "from", "to", "studies", "objects",
                                        "retrieved", "status", "detail"]), "Last 200 PACS reconciliation runs")
    rows = [[sc.dt(a.at), sc.text(a.username or ""), a.action, sc.text(a.target or ""), sc.text(a.detail or "")]
            for a in db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(1000))]
    add("audit_log.csv", _csv(rows, ["when", "user", "action", "target", "detail"]),
        "Last 1000 audit entries (user names replaced by tokens)")

    budget = log_mb * 1024 * 1024
    logs = sorted(s.log_dir.glob("dosetrack.log*"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if s.log_dir.is_dir() else []
    n_logs = 0
    for p in logs:
        data = p.read_bytes()[-budget:]
        budget -= len(data)
        text_ = data.decode("utf-8", errors="replace")
        if not include_network:
            for _, h in health.configured_hosts():
                if h:
                    text_ = text_.replace(h, "[host]")
        add(f"logs/{p.name}", sc.text(text_), "Application log, de-identified")
        n_logs += 1
        if budget <= 0:
            break

    objs = []
    if rdsr_errors:
        objs += db.scalars(select(ReceivedObject).where(ReceivedObject.status == "error",
                                                        ReceivedObject.path.is_not(None))
                           .order_by(ReceivedObject.id.desc()).limit(max_rdsr)).all()
    if rdsr_study_ids:
        objs += db.scalars(select(ReceivedObject).where(ReceivedObject.study_id.in_(rdsr_study_ids),
                                                        ReceivedObject.status.in_(("stored", "merged")),
                                                        ReceivedObject.path.is_not(None))).all()
    seen, n_rdsr, rdsr_fail = set(), 0, []
    for r in objs[: max_rdsr * 2]:
        if r.id in seen or not r.path or not Path(r.path).exists():
            continue
        seen.add(r.id)
        try:
            ds = pydicom.dcmread(r.path, force=True)
            pref = None
            if r.study_id:
                from .models import Study

                st = db.get(Study, r.study_id)
                pref = st.patient_id if st else None
            deidentify_dataset(ds, sc, patient_ref=pref)
            buf = io.BytesIO()
            try:
                ds.save_as(buf, enforce_file_format=True)
            except TypeError:  # pydicom < 3
                ds.save_as(buf, write_like_original=False)
            add(f"rdsr/{sc.ref('OBJ', r.id)}-{r.status}.dcm", buf.getvalue(),
                "Dose report de-identified with the DICOM PS3.15 Basic Profile")
            n_rdsr += 1
        except Exception as e:
            rdsr_fail.append(f"{sc.ref('OBJ', r.id)}: {type(e).__name__}")

    bundle_id = secrets.token_hex(4)
    manifest = {
        "bundle": bundle_id, "product": "DoseTrack", "version": __version__,
        "generated": sc.dt(datetime.now()), "requested_by": sc.text(requested_by) if requested_by else None,
        "dates": "All dates are moved back by one random whole number of weeks, the same throughout this bundle. "
                 "Times of day, intervals and weekdays are real. The offset is not recorded.",
        "tokens": "PT-, ST-, OBJ-, USER- tokens are keyed on the site's database rows with a key that never "
                  "leaves the server. The site can look one up with `dosetrack diag-lookup <token>`.",
        "dicom": "PS3.15 Annex E Basic Application Level Confidentiality Profile with options 113105 Clean "
                 "Descriptors, 113107 Modified Dates, 113108 Retain Patient Characteristics, 113109 Retain "
                 "Device Identity. Private attributes removed.",
        "options": {"include_network_settings": include_network, "dose_reports_that_failed": rdsr_errors,
                    "dose_reports_for_studies": len(rdsr_study_ids or [])},
        "never_included": NEVER,
        "counts": {"log_files": n_logs, "dose_reports": n_rdsr, "dose_report_failures": rdsr_fail},
        "files": [{"name": n, "bytes": len(d), "sha256": hashlib.sha256(d).hexdigest(), "contents": desc}
                  for n, d, desc in files],
    }
    readme = (
        "DoseTrack diagnostic bundle\n===========================\n\n"
        "Made on site from the DoseTrack server. DoseTrack does not send it anywhere: whoever downloaded it\n"
        "decides whether and how to send it.\n\nWhat is in it: see MANIFEST.json (every file, its size and SHA-256).\n\n"
        "Never included:\n" + "".join(f"  - {x}\n" for x in NEVER) + "\n"
        "Before sending, your IT or privacy officer can open every file: they are plain text (JSON, CSV, logs)\n"
        "except the de-identified DICOM dose reports in rdsr/, which any DICOM viewer can open.\n"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in [("README.txt", readme.encode()), ("MANIFEST.json", js(manifest).encode())] + \
                [(n, d) for n, d, _ in files]:
            zi = zipfile.ZipInfo(f"dosetrack-diagnostics-{bundle_id}/{name}", date_time=ZIP_TIME)
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, data)
    return out.getvalue(), manifest
