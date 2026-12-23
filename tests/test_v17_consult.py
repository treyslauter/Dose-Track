"""v0.17 (One Physics edition): consultant role over the hospital VPN, sites overview, opt-in de-identified digest."""

import random
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from tests.test_v07 import _csrf, _login


def _setup(db, monkeypatch=None):
    from dosetrack.auth import create_user
    from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Device, Study
    from dosetrack.web.app import create_app

    with db.session_scope() as s:
        create_user(s, "admin", "admin-password-1", "admin")
        create_user(s, "phys", "physicist-pw-123", "physicist")
        create_user(s, "trey", "consultant-pw-12", "consultant", full_name="Consulting Physicist")
    rng = random.Random(7)
    now = datetime.now()
    ingest_dataset(make_fluoro_rdsr(dict(id="MRN-778899", name="Zebra^Quentin", dob=date(1950, 1, 1), sex="M"),
                                    now - timedelta(hours=3), DEVICES[0], target_kar_gy=6.5, fluoro_min=40,
                                    desc="Embolization", rng=rng, accession="ACC-5551234"), "test")
    for i in range(6):
        ingest_dataset(make_ct_rdsr(dict(id=f"CT{i}", name=f"Ct^Patient{i}", dob=date(1970, 1, 1), sex="F"),
                                    now - timedelta(days=1 + i), DEVICES[3 + i % 2], exam="abdpel", rng=rng), "test")
    with db.session_scope() as s:
        for d in s.query(Device):
            d.institution = "North Hospital" if d.category == "XA" else "South Clinic"
        assert s.query(Study).count() == 7
    return TestClient(create_app())


def test_consultant_role_home_audit_and_limits(db):
    from dosetrack.auth import ROLES, has_role
    from dosetrack.models import AuditLog, User

    assert ROLES.index("physicist") < ROLES.index("consultant") < ROLES.index("admin")
    c = _setup(db)
    r = c.post("/login", data={"username": "trey", "password": "consultant-pw-12", "next": "/"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/consult"
    page = c.get("/consult")
    assert page.status_code == 200
    assert "North Hospital" in page.text and "South Clinic" in page.text and "Sites overview" in page.text
    assert "every page you open is recorded" in page.text
    assert "New alerts per 100 exams (count)" in page.text and "Week starting (date)" in page.text  # axis titles
    # physicist work is open, administration is not
    assert c.get("/review").status_code == 200
    assert c.get("/system/consult").status_code == 200
    tok = _csrf(c, "/system/consult")
    assert c.post("/system/consult/digest", data={"csrf": tok, "enabled": "1", "recipients": "x@y.org"},
                  follow_redirects=False).status_code == 403
    assert c.post("/users", data={"csrf": tok, "username": "x", "password": "longpassword1", "role": "admin"},
                  follow_redirects=False).status_code == 403
    # the site link switches the header site and opens the review queue
    r = c.get("/consult/go", params={"site": "North Hospital", "next": "/review"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/review"
    assert c.get("/consult/go", params={"next": "https://evil.example"}, follow_redirects=False).headers["location"] == "/review"
    with db.session_scope() as s:
        views = [a.target for a in s.query(AuditLog).filter_by(username="trey", action="consultant_view")]
        assert "/consult" in views and "/review" in views
        u = s.query(User).filter_by(username="trey").one()
        assert has_role(u, "physicist") and not has_role(u, "admin")


def test_consultant_network_and_end_date(db, monkeypatch):
    from dosetrack import consult as C
    from dosetrack.config import get_settings
    from dosetrack.models import User

    c = _setup(db)
    # VPN pool only: the test client is not in it, so the consultant is refused but staff are not
    monkeypatch.setenv("DOSETRACK_CONSULTANT_NETWORKS", "10.8.0.0/16")
    get_settings.cache_clear()
    r = c.post("/login", data={"username": "trey", "password": "consultant-pw-12", "next": "/"})
    assert "only be used through the hospital" in r.text
    _login(c, "phys", "physicist-pw-123")
    c.get("/logout")
    u = SimpleNamespace(role="consultant", access_expires=None)
    assert C.access_problem(u, "10.8.4.2") is None and C.access_problem(u, "192.168.1.5")
    assert C.access_problem(SimpleNamespace(role="physicist", access_expires=None), "192.168.1.5") is None
    # forwarded address believed only from a trusted proxy
    monkeypatch.setenv("DOSETRACK_TRUSTED_PROXIES", "172.17.0.1")
    get_settings.cache_clear()
    req = lambda host, xff: SimpleNamespace(client=SimpleNamespace(host=host), headers={"x-forwarded-for": xff})
    assert C.client_ip(req("172.17.0.1", "10.8.0.9")) == "10.8.0.9"
    assert C.client_ip(req("192.168.9.9", "10.8.0.9")) == "192.168.9.9"
    monkeypatch.delenv("DOSETRACK_CONSULTANT_NETWORKS")
    monkeypatch.delenv("DOSETRACK_TRUSTED_PROXIES")
    get_settings.cache_clear()
    # end date: a live session is dropped and sign-in is refused
    _login(c, "trey", "consultant-pw-12")
    assert c.get("/consult").status_code == 200
    with db.session_scope() as s:
        s.query(User).filter_by(username="trey").one().access_expires = datetime.now() - timedelta(minutes=1)
    assert c.get("/consult", follow_redirects=False).status_code == 303
    r = c.post("/login", data={"username": "trey", "password": "consultant-pw-12", "next": "/"})
    assert "access ended" in r.text
    # admin sets and clears the end date on the users page
    _login(c, "admin", "admin-password-1")
    with db.session_scope() as s:
        uid = s.query(User).filter_by(username="trey").one().id
    tok = _csrf(c, "/users")
    assert "Access ends" in c.get("/users").text
    c.post(f"/users/{uid}", data={"csrf": tok, "action": "expires", "expires": "2099-03-31"})
    with db.session_scope() as s:
        assert s.get(User, uid).access_expires.date() == date(2099, 3, 31)
    assert C.idle_minutes(SimpleNamespace(role="consultant")) == 15
    assert C.idle_minutes(SimpleNamespace(role="physicist")) == 30


def test_overview_counts_by_site(db):
    from dosetrack import consult as C

    _setup(db)
    with db.session_scope() as s:
        ov = C.overview(s, days=30)
        rows = {r["site"]: r for r in ov["rows"]}
        assert set(rows) == {"North Hospital", "South Clinic"}
        assert rows["North Hospital"]["exams_fl"] == 1 and rows["North Hospital"]["kar_5gy"] == 1
        assert rows["North Hospital"]["alerts"] >= 1 and rows["North Hospital"]["open_critical"] + rows["North Hospital"]["open_warning"] >= 1
        assert rows["South Clinic"]["exams_ct"] == 6
        assert ov["total"]["exams"] == 7
        assert ov["rows"][0]["site"] == "North Hospital"  # most needing attention first
        tr = C.weekly_trend(s, weeks=4)
        assert len(tr["weeks"]) == 4 and {x["site"] for x in tr["series"]} == {"North Hospital", "South Clinic"}


def test_digest_opt_in_deidentified_and_logged(db, monkeypatch):
    from dosetrack import consult as C
    from dosetrack.config import get_settings
    from dosetrack.models import AuditLog, ConsultDigest

    c = _setup(db)
    sent = []
    monkeypatch.setattr(C, "_send_mail", lambda to, subj, body: sent.append((to, subj, body)))
    with db.session_scope() as s:
        cfg = C.digest_config(s)
        assert cfg["enabled"] is False  # opt-in
        with pytest.raises(PermissionError):
            C.send_digest(s, "manual:test")
    assert not sent

    _login(c, "admin", "admin-password-1")
    page = c.get("/system/consult")
    assert page.status_code == 200 and "Next digest, as it would be sent now" in page.text
    tok = _csrf(c, "/system/consult")
    r = c.post("/system/consult/digest", data={"csrf": tok, "enabled": "1", "frequency": "daily", "hour": "6",
                                                "weekday": "0", "recipients": "bad address", "max_items": "10"},
               follow_redirects=False)
    assert "err=" in r.headers["location"]
    c.post("/system/consult/digest", data={"csrf": tok, "enabled": "1", "frequency": "daily", "hour": "6", "weekday": "0",
                                           "recipients": "physicist@onephysics.example", "max_items": "10",
                                           "pseudonymise_scanners": "1", "link_base": "https://dosetrack.hospital.local"})
    r = c.post("/system/consult/send", data={"csrf": tok}, follow_redirects=False)
    assert "sent" in r.headers["location"]
    assert len(sent) == 1
    to, subj, body = sent[0]
    assert to == "physicist@onephysics.example"
    for secret in ("Zebra", "Quentin", "MRN-778899", "ACC-5551234", "Ct^Patient", "1950", "IR-SUITE-1", "Angio X9"):
        assert secret not in body and secret not in subj, secret
    assert re.search(r"\d{4}-\d{2}-\d{2}", body) is None  # no dates
    assert "North Hospital" in body and "#" in body and "https://dosetrack.hospital.local/alerts/" in body
    assert "XA A" in body  # pseudonymised scanner
    with db.session_scope() as s:
        rec = s.query(ConsultDigest).one()
        assert rec.sent and rec.body == body and len(rec.sha256) == 64 and rec.trigger == "manual:admin"
        assert s.query(AuditLog).filter_by(action="consult_digest").count() == 1
        assert s.query(AuditLog).filter_by(action="consult_digest_settings").count() == 1
        rid = rec.id
    assert body in c.get(f"/system/consult/digest/{rid}").text.replace("&#39;", "'").replace("&gt;", ">") or \
        rec.sha256 in c.get(f"/system/consult/digest/{rid}").text

    # schedule: daily at 06:00, once a day; weekly only on its day
    cfg = dict(C.DIGEST_DEFAULTS, enabled=True, frequency="daily", hour=6)
    six = datetime(2027, 1, 4, 6, 5)  # a Monday
    assert C.is_due(cfg, six, None) and not C.is_due(cfg, six, six - timedelta(minutes=3))
    assert not C.is_due(cfg, six.replace(hour=7), None)
    wk = dict(cfg, frequency="weekly", weekday=2)
    assert not C.is_due(wk, six, None) and C.is_due(wk, six + timedelta(days=2), None)
    assert not C.is_due(dict(cfg, enabled=False), six, None)

    # IT can forbid it whatever the app says
    monkeypatch.setenv("DOSETRACK_CONSULT_DIGEST_ALLOWED", "false")
    get_settings.cache_clear()
    with db.session_scope() as s:
        with pytest.raises(PermissionError):
            C.send_digest(s, "manual:test")
    assert len(sent) == 1
    assert "Switched off by IT" in c.get("/system/consult").text

    # physicists see the settings and every digest but cannot change them
    c.get("/logout")
    _login(c, "phys", "physicist-pw-123")
    assert c.get("/system/consult").status_code == 200
    tok = _csrf(c, "/system/consult")
    assert c.post("/system/consult/send", data={"csrf": tok}, follow_redirects=False).status_code == 403
