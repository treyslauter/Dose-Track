"""Directory sign-on (LDAP/AD, using ldap3's in-memory mock server), lockout and idle timeout."""

import pytest
from ldap3 import MOCK_SYNC, Connection, Server

GROUP_PHYS = "CN=DoseTrack-Physicists,OU=Groups,DC=hosp,DC=local"
GROUP_VIEW = "CN=DoseTrack-Viewers,OU=Groups,DC=hosp,DC=local"
ENTRIES = {
    "CN=svc-dosetrack,OU=Service,DC=hosp,DC=local": {"userPassword": "svc-pw", "objectClass": "user",
                                                     "sAMAccountName": "svc-dosetrack"},
    "CN=Pat Physicist,OU=Users,DC=hosp,DC=local": {"userPassword": "right-pw", "objectClass": "user",
                                                   "sAMAccountName": "pphys", "displayName": "Pat Physicist",
                                                   "mail": "pphys@hosp.local", "memberOf": [GROUP_PHYS]},
    "CN=No Group,OU=Users,DC=hosp,DC=local": {"userPassword": "pw", "objectClass": "user",
                                              "sAMAccountName": "nogroup", "memberOf": []},
}


@pytest.fixture()
def ldap_env(db, monkeypatch):
    from dosetrack import ldap_auth
    from dosetrack.config import get_settings

    env = {"LDAP_ENABLED": "true", "LDAP_URL": "ldap://mock", "LDAP_BIND_DN": "CN=svc-dosetrack,OU=Service,DC=hosp,DC=local",
           "LDAP_BIND_PASSWORD": "svc-pw", "LDAP_USER_BASE": "OU=Users,DC=hosp,DC=local",
           "LDAP_GROUP_PHYSICIST": GROUP_PHYS, "LDAP_GROUP_VIEWER": GROUP_VIEW, "LDAP_NESTED_GROUPS": "false",
           "LOGIN_MAX_FAILURES": "3"}
    for k, v in env.items():
        monkeypatch.setenv("DOSETRACK_" + k, v)
    get_settings.cache_clear()
    server = Server("mock")

    def mock_conn(_server, user, password, _strategy=None):
        c = Connection(server, user=user, password=password, client_strategy=MOCK_SYNC)
        for dn, attrs in ENTRIES.items():
            c.strategy.add_entry(dn, attrs)
        return c

    monkeypatch.setattr(ldap_auth, "_connection", mock_conn)
    monkeypatch.setattr(ldap_auth, "_server", lambda get_info=None: server)
    return db


def test_directory_login_maps_role(ldap_env):
    from dosetrack.auth import login

    with ldap_env.session_scope() as s:
        u, err = login(s, "pphys", "right-pw")
        assert err is None and u.role == "physicist" and u.auth_source == "ldap"
        assert u.full_name == "Pat Physicist" and u.email == "pphys@hosp.local"
        assert u.password_hash == "!ldap"  # no password stored
    with ldap_env.session_scope() as s:
        assert login(s, "pphys", "wrong")[0] is None
        assert login(s, "nogroup", "pw")[0] is None  # valid password but not in a DoseTrack group
        assert login(s, "pphys*)(|(cn=*", "x")[0] is None  # filter injection is escaped


def test_lockout(ldap_env):
    from dosetrack.auth import create_user, login

    with ldap_env.session_scope() as s:
        create_user(s, "breakglass", "local-admin-pw", "admin")
    with ldap_env.session_scope() as s:
        for _ in range(3):
            assert login(s, "breakglass", "nope")[0] is None
        u, err = login(s, "breakglass", "local-admin-pw")  # correct password, but locked
        assert u is None and "locked" in err
    with ldap_env.session_scope() as s:
        for _ in range(3):
            login(s, "ghost-user", "x")
        assert "locked" in login(s, "ghost-user", "x")[1]


def test_local_account_cannot_be_hijacked_by_directory(ldap_env):
    from dosetrack.auth import create_user, login

    with ldap_env.session_scope() as s:
        create_user(s, "pphys", "local-pw-123456", "viewer")
    with ldap_env.session_scope() as s:
        u, _ = login(s, "pphys", "right-pw")  # directory password must not unlock the local account
        assert u is None


def test_idle_timeout_and_headers(db, monkeypatch):
    from fastapi.testclient import TestClient

    from dosetrack.auth import create_user
    from dosetrack.config import get_settings
    from dosetrack.web import deps
    from dosetrack.web.app import create_app

    with db.session_scope() as s:
        create_user(s, "u1", "user-one-pw-1", "viewer")
    c = TestClient(create_app())
    c.post("/login", data={"username": "u1", "password": "user-one-pw-1", "next": "/"})
    r = c.get("/")
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert "default-src 'self'" in r.headers["content-security-policy"]
    real = deps.time.time
    monkeypatch.setattr(deps.time, "time", lambda: real() + get_settings().session_idle_timeout_min * 60 + 5)
    assert c.get("/", follow_redirects=False).status_code == 303
