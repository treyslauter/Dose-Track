"""Command line: dosetrack <command>.

  init                     create tables and load the default alert rules
  create-user NAME --role  add a user (prompts for password)
  serve [--with-scp]       run the web app (optionally with the DICOM receiver in-process)
  scp                      run only the DICOM receiver
  import PATH...           ingest RDSR files or folders (recursive)
  demo [--patients N]      load a synthetic demo population
  reevaluate               re-run alert rules against all stored studies
  pacs-echo                test the PACS connection
  pacs-query --from --to   find RDSRs in PACS and retrieve missing ones (back-load history)
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys
from pathlib import Path


def _setup_logging(level: str):
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pynetdicom").setLevel(logging.WARNING)


def cmd_init(args):
    from .db import create_all, session_scope
    from .seed import seed_all

    create_all()
    with session_scope() as s:
        added = seed_all(s)
    print("Database ready. Added: " + ", ".join(f"{v} {k}" for k, v in added.items()) + ".")


def cmd_create_user(args):
    from .auth import create_user
    from .db import create_all, session_scope

    create_all()
    pw = args.password or os.environ.get("DOSETRACK_NEW_USER_PASSWORD") or getpass.getpass("Password: ")
    if len(pw) < 10:
        sys.exit("Password must be at least 10 characters")
    with session_scope() as s:
        create_user(s, args.username, pw, args.role, args.full_name)
    print(f"User {args.username} ({args.role}) created.")


def cmd_serve(args):
    import uvicorn

    from .web.app import create_app

    uvicorn.run(create_app(with_scp=args.with_scp), host=args.host, port=args.port, log_level="info",
                proxy_headers=True)


def cmd_scp(args):
    from .db import create_all
    from .scp import run_scp

    create_all()
    run_scp(block=True)


def cmd_import(args):
    from .db import create_all
    from .ingest import ingest_path

    create_all()
    files: list[Path] = []
    for p in args.paths:
        p = Path(p)
        files.extend(sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [p])
    tally: dict[str, int] = {}
    for f in files:
        r = ingest_path(f, "import")
        tally[r.status] = tally.get(r.status, 0) + 1
        if args.verbose or r.status == "error":
            print(f"{r.status:9} {f}  {r.detail}")
    print("Done:", ", ".join(f"{k} {v}" for k, v in sorted(tally.items())) or "no files")


def cmd_demo(args):
    from .db import create_all, session_scope
    from .demo import generate_population
    from .ingest import ingest_dataset
    from .seed import seed_all

    create_all()
    with session_scope() as s:
        seed_all(s)
    n = 0
    for ds in generate_population(n_patients=args.patients, days=args.days, seed=args.seed):
        ingest_dataset(ds, "demo")
        n += 1
    from .demo import demo_protocol_changes, fleet_population, synthetic_image_quality

    if not args.no_fleet:
        for ds in fleet_population(seed=args.seed + 14):
            ingest_dataset(ds, "demo")
            n += 1
    with session_scope() as s:
        demo_protocol_changes(s)
        k = synthetic_image_quality(s)
        from .fleet import scan_signals
        from .library import refresh

        refresh(s)
        scan_signals(s)
    print(f"Loaded {n} synthetic dose reports; synthetic image noise on {k} CT exams.")


def cmd_pacs_echo(args):
    from .pacs import echo

    print("PACS C-ECHO:", "OK" if echo() else "FAILED")


def cmd_pacs_query(args):
    from datetime import date, timedelta

    from .db import create_all
    from .pacs import run_query

    create_all()
    d2 = date.fromisoformat(args.to) if args.to else date.today()
    d1 = date.fromisoformat(args.date_from) if args.date_from else d2 - timedelta(days=args.days - 1)
    r = run_query(d1, d2, "cli")
    print(f"{r.studies} studies, {r.found} dose reports in PACS, {r.already_have} already here, "
          f"{r.retrieved} retrieved, {r.failed} failed")
    for e in r.errors[:20]:
        print("  ", e)


def cmd_reevaluate(args):
    from .alerts import reevaluate_all
    from .db import session_scope

    with session_scope() as s:
        print(f"{reevaluate_all(s)} new alerts")


def cmd_reparse(args):
    """Re-read saved dose reports with the current parser and code aliases (v0.15)."""
    from datetime import datetime

    from .db import create_all, session_scope
    from .reparse import run

    create_all()
    since = datetime.strptime(args.since, "%Y-%m-%d") if args.since else None
    with session_scope() as s:
        res = run(s, device_ids=args.device or None, since=since, retry=not args.no_retry,
                  progress=lambda n, t, r: print(f"  {n}/{t} studies", flush=True))
    print(res.summary())
    for e in res.errors[:20]:
        print("  could not read:", e)


def cmd_recompute(args):
    """Recompute skin dose maps and SSDE for stored studies (after an upgrade or a method change)."""
    from sqlalchemy import select

    from . import skindose
    from .alerts import reevaluate_all
    from .db import create_all, session_scope
    from .models import Study
    from .seed import seed_all
    from .ssde import apply_ssde

    create_all()
    with session_scope() as s:
        seed_all(s)
        n_xa = skindose.recompute_all(s)
        n_ct = 0
        from .organdose import update_study as organ_dose

        from .ecqm import params as cms_params, update_study as cms_update
        from .ingest import _recompute as totals

        prm = cms_params(s)
        for st in s.scalars(select(Study).where(Study.modality == "CT")):
            for ev in st.events:  # reclassify with the current rules (v0.7: wide-beam volume scans)
                ev.is_monitoring = None
            totals(st)  # classifies bolus-tracking series and refreshes summed CTDIvol
            apply_ssde(st)
            if st.size_overrides:
                from .ssde import apply_size_overrides

                apply_size_overrides(st, st.size_overrides)
            organ_dose(st)
            cms_update(st, s, prm)
            n_ct += 1
        s.flush()
        new = reevaluate_all(s)
    print(f"Skin dose maps: {n_xa} studies; SSDE, organ dose and CMS1074: {n_ct} CT studies; {new} new alerts")


def cmd_drift_check(args):
    from .db import create_all, session_scope
    from .fleet import notify_signals, scan_signals
    from .library import refresh

    create_all()
    with session_scope() as s:
        n = refresh(s)
        new = scan_signals(s)
        sent = notify_signals(new)
    print(f"Protocol library: {n} scanner protocols. Drift: {len(new)} new signal(s), {sent} notified.")


def cmd_wed_fetch(args):
    from .db import create_all
    from .pacs import fetch_missing_wed

    create_all()
    r = fetch_missing_wed(days=args.days)
    print(f"{r['studies']} CT studies without patient size or noise, {r['requested']} retrieved, {r['failed']} failed")


def cmd_health(args):
    from .db import create_all, session_scope
    from .health import record, run_checks

    create_all()
    with session_scope() as db:
        res = run_checks(db, deep=args.deep)
        record(db, res, notify=not args.no_notify)
    worst = 0
    for r in res:
        print(f"[{r['status'].upper():4}] {r['label']}: {r['detail']}")
        worst = max(worst, {"ok": 0, "off": 0, "warn": 1, "fail": 2}[r["status"]])
    sys.exit(worst)


def cmd_selftest(args):
    from .db import create_all
    from .selftest import run_and_record

    create_all()
    run = run_and_record(args.trigger)
    for r in run.results:
        print(f"{'PASS' if r['ok'] else 'FAIL'}  {r['name']}: {r['detail']}")
    print(f"Self-test {'passed' if run.passed else 'FAILED'} in {run.duration_s} s (version {run.version})")
    sys.exit(0 if run.passed else 1)


def cmd_diag_bundle(args):
    from .db import create_all, session_scope
    from .diagnostics import build_bundle

    create_all()
    ids = [int(x) for x in args.studies.split(",") if x.strip()] if args.studies else None
    with session_scope() as db:
        data, man = build_bundle(db, include_network=args.include_network, rdsr_errors=not args.no_rdsr,
                                 rdsr_study_ids=ids, requested_by="cli")
    out = Path(args.out or f"dosetrack-diagnostics-{man['bundle']}.zip")
    out.write_bytes(data)
    print(f"Wrote {out} ({len(data) / 1e6:.1f} MB, {len(man['files'])} files). Review MANIFEST.json before sending.")


def cmd_diag_lookup(args):
    from .db import session_scope
    from .deid import lookup

    with session_scope() as db:
        hits = lookup(args.token, db)
    print("\n".join(hits) if hits else "No match in this database")


def cmd_summary_export(args):
    from .db import create_all, session_scope
    from .summary import build_summary

    create_all()
    with session_scope() as db:
        data, summ = build_summary(db, args.month, pseudonymize_sites=args.pseudonymize)
    out = Path(args.out or f"dosetrack-summary-{summ['month']}.zip")
    out.write_bytes(data)
    print(f"Wrote {out}: aggregate statistics for {summ['month']}")


def cmd_backup(args):
    from .updates import backup_database, prune_backups

    p = backup_database(args.label)
    if p is None:
        sys.exit("PostgreSQL: back up with pg_dump / pgBackRest (see the deployment guide)")
    n = prune_backups(args.keep)
    print(f"Backup written to {p}" + (f"; removed {n} older backup(s)" if n else ""))


def cmd_update(args):
    from . import updates

    try:
        if args.action == "keygen":
            kid = updates.keygen(args.private, args.public)
            print(f"Signing key {args.private} (keep it offline, never send it) and public key {args.public} "
                  f"(give this to each site's IT). Key id {kid}.")
        elif args.action == "build":
            m = updates.build(args.key, args.wheel, args.out, args.wheelhouse, args.notes or "", args.min_version)
            print(f"Wrote {args.out}: version {m['version']}, {len(m['files'])} files, signed by key {m['signer']}")
        elif args.action == "verify":
            m = updates.verify(args.package, args.trusted_keys, args.allow_downgrade)
            print(f"OK: DoseTrack {m['version']} signed by trusted key {m['verified_signer']} on {m['created']}; "
                  f"{len(m['files'])} files match the signed manifest.\nNotes: {m.get('notes') or '-'}")
        elif args.action == "install":
            r = updates.install(args.package, args.trusted_keys, args.allow_downgrade)
            print(f"Installed DoseTrack {r['manifest']['version']}. Database backup: {r['backup'] or 'n/a (PostgreSQL)'}")
            print(r.get("selftest", ""))
            print("Restart the DoseTrack service now." if r.get("selftest_ok") else
                  "SELF-TEST FAILED: see above. Roll back with the backup and the previous package if needed.")
    except updates.UpdateError as e:
        sys.exit(f"Update refused: {e}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="dosetrack", description="Fluoroscopy and CT radiation dose tracking")
    ap.add_argument("--log-level", default=os.environ.get("DOSETRACK_LOG_LEVEL", "info"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init").set_defaults(func=cmd_init)
    p = sub.add_parser("create-user")
    p.add_argument("username")
    p.add_argument("--role", default="viewer", choices=["viewer", "technologist", "physicist", "consultant", "admin"])
    p.add_argument("--full-name")
    p.add_argument("--password", help="(avoid on shared machines; prompts if omitted)")
    p.set_defaults(func=cmd_create_user)
    p = sub.add_parser("serve")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--with-scp", action="store_true", help="also run the DICOM receiver in this process")
    p.set_defaults(func=cmd_serve)
    sub.add_parser("scp").set_defaults(func=cmd_scp)
    p = sub.add_parser("import")
    p.add_argument("paths", nargs="+")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_import)
    p = sub.add_parser("demo")
    p.add_argument("--patients", type=int, default=60)
    p.add_argument("--days", type=int, default=180)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--no-fleet", action="store_true", help="skip the year of routine CT used by the fleet pages")
    p.set_defaults(func=cmd_demo)
    sub.add_parser("drift-check", help="refresh the protocol library, find CT protocol drift and notify"
                   ).set_defaults(func=cmd_drift_check)
    sub.add_parser("reevaluate").set_defaults(func=cmd_reevaluate)
    sub.add_parser("recompute", help="recompute skin dose maps and SSDE, then re-check alert rules"
                   ).set_defaults(func=cmd_recompute)
    p = sub.add_parser("reparse", help="re-read saved dose reports with the current software and code aliases")
    p.add_argument("--device", type=int, action="append", help="device id (repeatable); default all")
    p.add_argument("--since", help="only studies on or after YYYY-MM-DD")
    p.add_argument("--no-retry", action="store_true", help="do not retry reports that failed to parse before")
    p.set_defaults(func=cmd_reparse)
    p = sub.add_parser("wed-fetch", help="pull sample CT slices from PACS to measure patient size and image noise")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_wed_fetch)
    sub.add_parser("pacs-echo", help="test the PACS connection").set_defaults(func=cmd_pacs_echo)
    p = sub.add_parser("pacs-query", help="find RDSRs in PACS and retrieve the ones not yet received (back-load)")
    p.add_argument("--from", dest="date_from", help="YYYY-MM-DD")
    p.add_argument("--to", help="YYYY-MM-DD (default today)")
    p.add_argument("--days", type=int, default=2, help="if --from is omitted: this many days ending --to")
    p.set_defaults(func=cmd_pacs_query)

    p = sub.add_parser("health", help="run every health check now (exit code 0 ok, 1 warning, 2 failure)")
    p.add_argument("--deep", action="store_true", help="also C-ECHO the PACS")
    p.add_argument("--no-notify", action="store_true")
    p.set_defaults(func=cmd_health)
    p = sub.add_parser("selftest", help="run synthetic dose reports through the whole pipeline (throw-away database)")
    p.add_argument("--trigger", default="cli")
    p.set_defaults(func=cmd_selftest)
    p = sub.add_parser("diag-bundle", help="write a de-identified diagnostic bundle (zip) to send to a physicist")
    p.add_argument("--out")
    p.add_argument("--include-network", action="store_true", help="keep host names and directory DNs")
    p.add_argument("--no-rdsr", action="store_true", help="leave out de-identified copies of failed dose reports")
    p.add_argument("--studies", help="comma-separated study ids whose dose reports to include (de-identified)")
    p.set_defaults(func=cmd_diag_bundle)
    p = sub.add_parser("diag-lookup", help="what a token in a diagnostic bundle refers to (site only)")
    p.add_argument("token")
    p.set_defaults(func=cmd_diag_lookup)
    p = sub.add_parser("summary-export", help="de-identified monthly summary (aggregate numbers only)")
    p.add_argument("--month", help="YYYY-MM (default: last month)")
    p.add_argument("--pseudonymize", action="store_true", help="call scanners Scanner A, B, ...")
    p.add_argument("--out")
    p.set_defaults(func=cmd_summary_export)
    p = sub.add_parser("backup", help="online backup of the SQLite database to the backup folder")
    p.add_argument("--label", default="nightly")
    p.add_argument("--keep", type=int, default=14, help="routine backups to keep (pre-update backups are kept)")
    p.set_defaults(func=cmd_backup)
    p = sub.add_parser("update", help="signed offline update packages")
    usub = p.add_subparsers(dest="action", required=True)
    q = usub.add_parser("keygen", help="(developer) create the Ed25519 signing key pair")
    q.add_argument("--private", default="dosetrack-signing.key")
    q.add_argument("--public", default="dosetrack-signing.pub")
    q = usub.add_parser("build", help="(developer) build and sign an update package")
    q.add_argument("--key", required=True)
    q.add_argument("--wheel", required=True)
    q.add_argument("--wheelhouse", help="folder of dependency wheels to include for offline install")
    q.add_argument("--notes")
    q.add_argument("--min-version")
    q.add_argument("--out", required=True)
    for name in ("verify", "install"):
        q = usub.add_parser(name, help=f"(site) {name} an update package")
        q.add_argument("package")
        q.add_argument("--trusted-keys", help="default DOSETRACK_UPDATE_TRUSTED_KEYS")
        q.add_argument("--allow-downgrade", action="store_true")
    p.set_defaults(func=cmd_update)

    args = ap.parse_args(argv)
    _setup_logging(args.log_level)
    from .egress import install as guard
    from .logsetup import install_file_log

    guard()
    install_file_log()
    args.func(args)


if __name__ == "__main__":
    main()
