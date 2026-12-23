"""Sign-on against the hospital directory (Active Directory or any LDAP v3 server).

Flow: bind with the service account -> find the user -> bind as the user with their password (verifies it)
-> map directory group membership to a DoseTrack role -> create/update the local user record.
Passwords are never stored for directory users.
"""

from __future__ import annotations

import logging
import ssl
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .models import User

log = logging.getLogger(__name__)

_IN_CHAIN = "1.2.840.113556.1.4.1941"  # AD LDAP_MATCHING_RULE_IN_CHAIN (nested groups)


def _server(get_info=None):
    import ldap3

    s = get_settings()
    tls = None
    if s.ldap_url.startswith("ldaps://") or s.ldap_starttls:
        tls = ldap3.Tls(validate=ssl.CERT_REQUIRED, version=ssl.PROTOCOL_TLS_CLIENT,
                        ca_certs_file=s.ldap_ca_file or None)
    return ldap3.Server(s.ldap_url, tls=tls, get_info=get_info or ldap3.NONE, connect_timeout=10)


def _escape(value: str) -> str:
    from ldap3.utils.conv import escape_filter_chars

    return escape_filter_chars(value)


def _connection(server, user, password, client_strategy=None):
    import ldap3

    s = get_settings()
    kw = {"user": user, "password": password, "receive_timeout": 15, "raise_exceptions": False}
    if client_strategy:
        kw["client_strategy"] = client_strategy
    conn = ldap3.Connection(server, **kw)
    if s.ldap_starttls and not s.ldap_url.startswith("ldaps://"):
        conn.open()
        conn.start_tls()
    return conn


def _role_for(conn, user_dn: str, member_of: list[str]) -> str | None:
    s = get_settings()
    lowered = {g.lower() for g in member_of}
    for role, group in (("admin", s.ldap_group_admin), ("consultant", s.ldap_group_consultant),
                        ("physicist", s.ldap_group_physicist),
                        ("technologist", s.ldap_group_technologist),
                        ("viewer", s.ldap_group_viewer)):
        if not group:
            continue
        if group.lower() in lowered:
            return role
        if s.ldap_nested_groups:
            ok = conn.search(user_dn, f"(memberOf:{_IN_CHAIN}:={_escape(group)})", attributes=["cn"])
            if ok and conn.entries:
                return role
    return None


def ldap_authenticate(db: Session, username: str, password: str, *, _strategy=None, _server_obj=None) -> User | None:
    """Return the (created/updated) local User if the directory accepts the credentials and the user is in a
    mapped group; otherwise None. `_strategy`/`_server_obj` exist for tests (ldap3 MOCK_SYNC)."""
    s = get_settings()
    if not s.ldap_enabled or not username or not password:
        return None
    try:
        server = _server_obj or _server()
        svc = _connection(server, s.ldap_bind_dn, s.ldap_bind_password, _strategy)
        if not svc.bind():
            log.error("LDAP service-account bind failed: %s", svc.result)
            return None
        filt = s.ldap_user_filter.format(username=_escape(username))
        svc.search(s.ldap_user_base, filt, attributes=["displayName", "cn", "mail", "memberOf"])
        if len(svc.entries) != 1:
            return None
        entry = svc.entries[0]
        user_dn = entry.entry_dn
        user_conn = _connection(server, user_dn, password, _strategy)
        if not user_conn.bind():
            return None
        user_conn.unbind()
        member_of = [str(g) for g in entry.memberOf.values] if "memberOf" in entry else []
        role = _role_for(svc, user_dn, member_of)
        svc.unbind()
    except Exception:
        log.exception("LDAP authentication error")
        return None

    if role is None:
        log.warning("Directory user %s is not in any DoseTrack group", username)
        return None

    def attr(name):
        return str(entry[name].value) if name in entry and entry[name].value else None

    u = db.scalar(select(User).where(User.username == username.lower()))
    if u is None:
        u = User(username=username.lower(), password_hash="!ldap", auth_source="ldap")
        db.add(u)
    elif u.auth_source != "ldap":
        log.warning("Local account %s shadows a directory account; refusing LDAP login", username)
        return None
    u.role = role  # the directory is the source of truth for roles
    u.full_name = attr("displayName") or attr("cn") or u.full_name
    u.email = attr("mail") or u.email
    u.last_login = datetime.now().replace(microsecond=0)
    db.flush()
    return u if u.active else None
