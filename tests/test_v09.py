"""v0.9: keep it internal (air-gapped mode, diagnostic bundle, health checks, self-test, signed updates, summary)."""

import io
import json
import random
import socket
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr

NOW = datetime.now().replace(microsecond=0, second=0)
PT = dict(id="MRN7734221", name="Quixote^Rosalind^M", dob=date(1961, 3, 14), sex="F", weight=70)


def _ingest_some(n=4):
    from dosetrack.ingest import ingest_dataset

    rng = random.Random(3)
    ids = []
    for i in range(n):
        ds = make_ct_rdsr(PT, NOW - timedelta(days=i + 1), DEVICES[3], exam="chest", rng=rng, wed_cm=28)
        ds.AccessionNumber = f"ACCX{9000 + i}"
        ds.OperatorsName = "Tech^Tamsin"
        ids.append(ingest_dataset(ds, "scp:CT1").study_id)
    ds = make_fluoro_rdsr(PT, NOW - timedelta(days=2), DEVICES[0], target_kar_gy=2.0, fluoro_min=10, desc="Embo",
                          rng=rng)
    ids.append(ingest_dataset(ds, "scp:IR1").study_id)
    return ids


# ------------------------------------------------------------------------------------------ air-gapped mode

def test_airgap_blocks_public_and_allows_internal(db, monkeypatch):
    from dosetrack import egress
    from dosetrack.config import get_settings

    egress.install()
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    with pytest.raises(egress.EgressBlocked):
        s.connect(("1.1.1.1", 9))
    s.close()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    c = socket.create_connection(srv.getsockname(), timeout=2)  # loopback is always allowed
    c.close()
    srv.close()
    assert egress.allowed("10.20.30.40") and egress.allowed("192.168.1.5") and egress.allowed("fd00::1")
    assert not egress.allowed("8.8.8.8")
    monkeypatch.setenv("DOSETRACK_EGRESS_ALLOW", "203.0.113.0/24")
    get_settings.cache_clear()
    egress._allow_cache = None
    assert egress.allowed("203.0.113.7") and not egress.allowed("8.8.8.8")
    monkeypatch.setenv("DOSETRACK_AIRGAP", "false")
    get_settings.cache_clear()
    egress._check(socket.socket(), ("8.8.8.8", 53))  # off: no exception
    assert egress.status()["blocked_total"] >= 1


# ----------------------------------------------------------------------------------------- de-identification

def test_scrubber_replaces_identifiers_and_shifts_dates(db):
    from dosetrack.deid import Scrubber, lookup

    _ingest_some(2)
    with db.session_scope() as s:
        sc = Scrubber(shift_days=-70).load_from_db(s)
        line = ("2026-11-03 14:02:11 ERROR study for Quixote^Rosalind^M (MRN7734221) acc ACCX9000 "
                "uid 1.2.826.0.1.3680043.8.498.12345 born 19610314, call 505-555-0199, mail r.q@example.org, "
                "operator Tamsin Tech")
        out = sc.text(line)
        for bad in ("Quixote", "MRN7734221", "ACCX9000", "1.2.826.0.1", "19610314", "555-0199", "example.org",
                    "Tamsin", "2026-11-03"):
            assert bad not in out, (bad, out)
        assert "2026-08-25 14:02:11" in out  # 10 weeks back, time of day kept
        tok = next(t for t in out.split() if t.startswith("PT-"))
        assert any("MRN7734221" in h for h in lookup(tok.strip("()"), s))


def test_dicom_deidentification_keeps_dose(db):
    from pydicom import dcmread

    from dosetrack.deid import Scrubber, deidentify_dataset
    from dosetrack.rdsr.parser import parse_dataset
    from dosetrack.selftest import _bytes

    ds = make_ct_rdsr(PT, NOW, DEVICES[3], exam="abdpel", rng=random.Random(1))
    ds.InstitutionName = "Secret General"
    ds.OperatorsName = "Tech^Tamsin"
    ds.add_new(0x00091010, "LO", "private stuff")
    before = parse_dataset(ds)
    deidentify_dataset(ds, Scrubber(key=b"x" * 32, shift_days=-14))
    raw = _bytes(ds)
    for bad in (b"Quixote", b"MRN7734221", b"19610314", b"Secret General", b"Tamsin", b"private stuff"):
        assert bad not in raw, bad
    d2 = dcmread(io.BytesIO(raw))
    assert d2.PatientIdentityRemoved == "YES" and d2.PatientSex == "F"
    after = parse_dataset(d2)
    assert after.dlp_total_mgycm == before.dlp_total_mgycm
    assert [e.ctdivol_mgy for e in after.events] == [e.ctdivol_mgy for e in before.events]
    assert after.study_datetime == before.study_datetime - timedelta(days=14)


def test_diagnostic_bundle_has_no_phi_or_secrets(db, monkeypatch, tmp_path):
    from dosetrack.config import get_settings
    from dosetrack.diagnostics import build_bundle
    from dosetrack.models import ReceivedObject

    monkeypatch.setenv("DOSETRACK_SMTP_PASSWORD", "hunter2-smtp")
    monkeypatch.setenv("DOSETRACK_SECRET_KEY", "very-secret-session-key")
    monkeypatch.setenv("DOSETRACK_PACS_HOST", "pacs01.hospital.internal")
    get_settings.cache_clear()
    ids = _ingest_some(3)
    log_dir = get_settings().log_dir
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "dosetrack.log").write_text(
        "2026-11-03 10:00:00 WARNING ingest: odd report for MRN7734221 Quixote^Rosalind^M ACCX9001 "
        "from pacs01.hospital.internal\n")
    with db.session_scope() as s:  # make one archived object look like a parse failure
        ro = s.scalars(select(ReceivedObject).where(ReceivedObject.path.is_not(None))).first()
        ro.status = "error"
        data, man = build_bundle(s, rdsr_errors=True, rdsr_study_ids=ids[:1], requested_by="phys")
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    assert any(n.endswith("MANIFEST.json") for n in names) and any("/rdsr/" in n for n in names)
    blob = b"".join(z.read(n) for n in names)
    for bad in (b"MRN7734221", b"Quixote", b"ACCX9001", b"19610314", b"hunter2-smtp", b"very-secret-session-key",
                b"pacs01.hospital.internal", b"Tamsin"):
        assert bad not in blob, bad
    manifest = json.loads(z.read(next(n for n in names if n.endswith("MANIFEST.json"))))
    import hashlib

    for f in manifest["files"]:
        data_f = z.read(next(n for n in names if n.endswith("/" + f["name"])))
        assert hashlib.sha256(data_f).hexdigest() == f["sha256"]
    assert manifest["counts"]["dose_reports"] >= 1
    assert all(zi.date_time == (1980, 1, 1, 0, 0, 0) for zi in z.infolist())


# ------------------------------------------------------------------------------------------ health / selftest

def test_health_checks_and_local_alert(db, monkeypatch):
    from dosetrack import health
    from dosetrack.models import HealthState

    sent = []
    monkeypatch.setattr("dosetrack.notify.send_text", lambda subj, body: sent.append((subj, body)) or True)
    with db.session_scope() as s:
        res = health.run_checks(s)
        names = {r["name"] for r in res}
        assert {"database", "disk", "backup", "airgap", "selftest", "scanners"} <= names
        assert next(r for r in res if r["name"] == "database")["status"] == "ok"
        assert next(r for r in res if r["name"] == "selftest")["status"] == "warn"  # never run
        worse = health.record(s, res)
        assert worse and sent and "need attention" in sent[0][0]
        sent.clear()
        assert health.record(s, res) == [] and not sent  # unchanged: no repeat e-mail
        assert s.get(HealthState, "selftest").status == "warn"


def test_silent_scanner_detected(db):
    from dosetrack import health
    from dosetrack.models import Device, Study

    _ingest_some(1)
    with db.session_scope() as s:
        st = s.scalars(select(Study).where(Study.modality == "CT")).first()
        dev_id = st.device_id
        for i in range(20):  # 20 exams in the last month, none in the last 8 days
            s.add(Study(patient_id=st.patient_id, device_id=dev_id, study_instance_uid=f"9.9.{i}", modality="CT",
                        study_datetime=NOW, created_at=NOW - timedelta(days=8 + i)))
        s.flush()
        for x in s.scalars(select(Study).where(Study.device_id == dev_id)):
            x.created_at = min(x.created_at, NOW - timedelta(days=8))
        quiet = health.silent_scanners(s)
        assert any(q["device"] == s.get(Device, dev_id).label for q in quiet)


def test_selftest_passes_and_is_recorded(db):
    from dosetrack import __version__
    from dosetrack.models import SelfTestRun
    from dosetrack.selftest import run_and_record

    run = run_and_record("test")
    assert run.passed, [r for r in run.results if not r["ok"]]
    assert len(run.results) >= 9
    with db.session_scope() as s:
        assert s.scalar(select(SelfTestRun.version)) == __version__


# --------------------------------------------------------------------------------------------- signed updates

def _fake_wheel(tmp_path, version):
    w = tmp_path / f"dosetrack-{version}-py3-none-any.whl"
    with zipfile.ZipFile(w, "w") as z:
        z.writestr("dosetrack/__init__.py", f'__version__ = "{version}"\n')
    return w


def test_signed_update_verify_and_tamper(db, tmp_path):
    from dosetrack import updates

    priv, pub = tmp_path / "k.key", tmp_path / "k.pub"
    updates.keygen(str(priv), str(pub))
    with pytest.raises(updates.UpdateError):
        updates.keygen(str(priv), str(pub))  # never overwrite a signing key
    wh = tmp_path / "wh"
    wh.mkdir()
    (wh / "somedep-1.0-py3-none-any.whl").write_bytes(b"dep")
    pkg = tmp_path / "u.dtupdate"
    m = updates.build(str(priv), str(_fake_wheel(tmp_path, "9.9.0")), str(pkg), str(wh), notes="test")
    assert m["version"] == "9.9.0" and len(m["files"]) == 2
    ok = updates.verify(str(pkg), str(pub))
    assert ok["verified_signer"] == m["signer"]

    # tampered payload
    bad = tmp_path / "bad.dtupdate"
    with zipfile.ZipFile(pkg) as zin, zipfile.ZipFile(bad, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, zin.read(n) if not n.endswith(".whl") or "somedep" not in n else b"evil")
    with pytest.raises(updates.UpdateError, match="does not match"):
        updates.verify(str(bad), str(pub))
    # extra file not in the signed manifest
    extra = tmp_path / "extra.dtupdate"
    with zipfile.ZipFile(pkg) as zin, zipfile.ZipFile(extra, "w") as zout:
        for n in zin.namelist():
            zout.writestr(n, zin.read(n))
        zout.writestr("payload/wheels/evil-1.0-py3-none-any.whl", b"x")
    with pytest.raises(updates.UpdateError, match="not in the signed manifest"):
        updates.verify(str(extra), str(pub))
    # signed by someone else
    p2, q2 = tmp_path / "o.key", tmp_path / "o.pub"
    updates.keygen(str(p2), str(q2))
    with pytest.raises(updates.UpdateError, match="trusted key"):
        updates.verify(str(pkg), str(q2))
    # no trusted keys configured
    with pytest.raises(updates.UpdateError, match="No trusted update key"):
        updates.verify(str(pkg), "")
    # downgrade refused
    old = tmp_path / "old.dtupdate"
    updates.build(str(priv), str(_fake_wheel(tmp_path, "0.1.0")), str(old))
    with pytest.raises(updates.UpdateError, match="not newer"):
        updates.verify(str(old), str(pub))
    assert updates.verify(str(old), str(pub), allow_downgrade=True)


def test_update_install_backs_up_first(db, tmp_path):
    from dosetrack import updates

    priv, pub = tmp_path / "k.key", tmp_path / "k.pub"
    updates.keygen(str(priv), str(pub))
    pkg = tmp_path / "u.dtupdate"
    updates.build(str(priv), str(_fake_wheel(tmp_path, "9.9.0")), str(pkg))
    r = updates.install(str(pkg), str(pub), run_pip=False)
    assert r["backup"] and Path(r["backup"]).exists() and "pre-update" in r["backup"]
    assert "--no-index" in r["pip"]


# ------------------------------------------------------------------------------------------- monthly summary

def test_monthly_summary_is_aggregate_only(db):
    from dosetrack.summary import build_summary, month_bounds

    _ingest_some(4)
    month = (NOW - timedelta(days=1)).strftime("%Y-%m")
    with db.session_scope() as s:
        data, summ = build_summary(s, month, pseudonymize_sites=True)
    blob = b"".join(zipfile.ZipFile(io.BytesIO(data)).read(n) for n in zipfile.ZipFile(io.BytesIO(data)).namelist())
    for bad in (b"MRN7734221", b"Quixote", b"ACCX9000", b"CT-ED-1", b"IR-SUITE-1"):
        assert bad not in blob, bad
    cells = [r.get("CT") for r in summ["exams_by_scanner"] if r.get("CT")]
    assert cells and all(c == "<11" or c >= 11 for c in cells)
    assert month_bounds("2026-02") == (date(2026, 2, 1), date(2026, 2, 28))


# ------------------------------------------------------------------------------------------------ web pages

def test_health_page_and_downloads(db):
    from test_web import _client, _login

    from dosetrack.auth import create_user

    _ingest_some(2)
    with db.session_scope() as s:
        create_user(s, "tech", "technologist-pw-1", "technologist")
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/system/health")
    assert r.status_code == 200 and "Air-gapped mode" in r.text and "Diagnostic bundle" in r.text
    import re

    tok = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    r = c.post("/system/diagnostics", data={"csrf": tok, "rdsr_errors": "1"})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    assert b"MRN7734221" not in b"".join(zipfile.ZipFile(io.BytesIO(r.content)).read(n)
                                          for n in zipfile.ZipFile(io.BytesIO(r.content)).namelist())
    r = c.post("/system/summary", data={"csrf": tok, "month": NOW.strftime("%Y-%m")})
    assert r.status_code == 200 and r.content[:2] == b"PK"
    r = c.post("/system/selftest", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and "passed" in r.headers["location"]
    from fastapi.testclient import TestClient

    from dosetrack.web.app import create_app

    t = TestClient(create_app())
    _login(t, "tech", "technologist-pw-1")
    assert t.get("/system/health", follow_redirects=False).status_code in (303, 403)
