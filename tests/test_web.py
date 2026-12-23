import random
import re
from datetime import datetime

from fastapi.testclient import TestClient

from dosetrack.demo import DEVICES, make_fluoro_rdsr


def _client(db):
    from dosetrack.auth import create_user
    from dosetrack.web.app import create_app

    with db.session_scope() as s:
        create_user(s, "phys", "physicist-pw-123", "physicist")
        create_user(s, "view", "viewer-pw-12345", "viewer")
    return TestClient(create_app())


def _login(c, user, pw):
    r = c.post("/login", data={"username": user, "password": pw, "next": "/"}, follow_redirects=False)
    assert r.status_code == 303


def _csrf(c, path="/upload"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def test_login_required(db):
    c = _client(db)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and "/login" in r.headers["location"]
    assert c.get("/api/v1/studies").status_code == 401
    assert c.get("/api/v1/health").status_code == 200


def test_upload_and_pages(db, tmp_path):
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    ds = make_fluoro_rdsr(dict(id="W1", name="Web^Test", dob=datetime(1950, 1, 1).date(), sex="M"),
                          datetime(2026, 3, 3, 10), DEVICES[0], target_kar_gy=6, fluoro_min=70, desc="Emb",
                          rng=random.Random(5))
    f = tmp_path / "x.dcm"
    ds.save_as(str(f), enforce_file_format=True)
    token = _csrf(c)
    r = c.post("/upload", data={"csrf": token}, files=[("files", ("x.dcm", f.read_bytes()))])
    assert r.status_code == 200 and "stored" in r.text
    for path in ["/", "/alerts", "/studies", "/studies/1", "/patients", "/patients/1", "/analytics", "/rules",
                 "/rules/1", "/devices", "/system", "/users", "/help", "/studies?format=csv", "/protocols",
                 "/protocols?status=all", "/protocols/standard", "/protocols/standard/1", "/protocols/standard/new",
                 "/analytics?group=raw", "/analytics?modality=XA", "/studies?protocol=1", "/rules/new"]:
        assert c.get(path).status_code == 200, path
    alerts = c.get("/api/v1/alerts").json()
    assert any("SRDL" in a["title"] for a in alerts)
    aid = alerts[0]["id"]
    r = c.post(f"/alerts/{aid}", data={"csrf": _csrf(c, f"/alerts/{aid}"), "action": "acknowledge", "notes": "ok", "outcome": "action"},
               follow_redirects=False)
    assert r.status_code == 303
    assert c.get(f"/api/v1/alerts?status=acknowledged").json()[0]["acknowledged_by"] == "phys"


def test_csrf_and_roles(db):
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    assert c.post("/rules-reevaluate", data={"csrf": "bad"}).status_code == 400
    c2 = TestClient(c.app)
    _login(c2, "view", "viewer-pw-12345")
    assert c2.get("/upload").status_code == 403


def test_protocol_bulk_map(db, tmp_path):
    from sqlalchemy import select

    from dosetrack.models import ProtocolMapping, StandardProtocol

    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    ds = make_fluoro_rdsr(dict(id="W2", name="Web^Two", dob=datetime(1950, 1, 1).date(), sex="M"),
                          datetime(2026, 3, 3, 10), DEVICES[0], target_kar_gy=1, fluoro_min=5, desc="MYSTERY PROC",
                          rng=random.Random(6))
    f = tmp_path / "y.dcm"
    ds.save_as(str(f), enforce_file_format=True)
    c.post("/upload", data={"csrf": _csrf(c)}, files=[("files", ("y.dcm", f.read_bytes()))])
    with db.session_scope() as s:
        m = s.scalar(select(ProtocolMapping))
        sp = s.scalar(select(StandardProtocol).where(StandardProtocol.name == "ERCP"))
        mid, spid = m.id, sp.id
    r = c.post("/protocols", data={"csrf": _csrf(c, "/protocols"), "ids": [str(mid)], "action": "map",
                                   "standard_protocol_id": str(spid)}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        m = s.get(ProtocolMapping, mid)
        assert m.status == "approved" and m.standard_protocol_id == spid and m.reviewed_by == "phys"
    r = c.post("/protocols", data={"csrf": _csrf(c, "/protocols"), "single": str(mid), f"row_{mid}": str(spid)},
               follow_redirects=False)
    assert r.status_code == 303
