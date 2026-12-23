"""Users, passwords, API keys and role checks."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

import bcrypt
from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AuditLog, User

# ascending privilege. v0.17: an outside consulting physicist can do what a physicist does, but not administer
ROLES = ["viewer", "technologist", "physicist", "consultant", "admin"]


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode()[:72], bcrypt.gensalt()).decode()


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode()[:72], hashed.encode())
    except ValueError:
        return False


def hash_api_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_api_key(session: Session, user: User) -> str:
    key = "dt_" + secrets.token_urlsafe(32)
    user.api_key_hash = hash_api_key(key)
    session.flush()
    return key


def authenticate(session: Session, username: str, password: str) -> User | None:
    """Local-account check only (no lockout). Directory users can't sign in with a local password."""
    u = session.scalar(select(User).where(User.username == username, User.active.is_(True)))
    if u and u.auth_source == "local" and verify_password(password, u.password_hash):
        return u
    return None


# Failed attempts for usernames that have no local record (so unknown names are throttled too)
_unknown_failures: dict[str, tuple[int, datetime]] = {}


def login(session: Session, username: str, password: str) -> tuple[User | None, str | None]:
    """Full sign-in: lockout check, local account, then the hospital directory. Returns (user, error)."""
    from .config import get_settings
    from .ldap_auth import ldap_authenticate

    s = get_settings()
    now = datetime.now()
    key = username.strip().lower()
    u = session.scalar(select(User).where(User.username.in_((username.strip(), key))))
    if u is not None and u.locked_until and u.locked_until > now:
        return None, "Account temporarily locked after repeated failed sign-ins. Try again later."
    cnt, until = _unknown_failures.get(key, (0, now))
    if u is None and cnt >= s.login_max_failures and until > now:
        return None, "Account temporarily locked after repeated failed sign-ins. Try again later."

    ok: User | None = None
    if u is not None and u.auth_source == "local":
        if s.allow_local_login and u.active and verify_password(password, u.password_hash):
            ok = u
    elif s.ldap_enabled:
        ok = ldap_authenticate(session, key, password)

    if ok is not None:
        ok.failed_logins, ok.locked_until, ok.last_login = 0, None, now.replace(microsecond=0)
        _unknown_failures.pop(key, None)
        return ok, None

    lock = timedelta(minutes=s.login_lockout_min)
    if u is not None:
        u.failed_logins = (u.failed_logins or 0) + 1
        if u.failed_logins >= s.login_max_failures:
            u.locked_until, u.failed_logins = now + lock, 0
    else:
        cnt = cnt + 1 if until > now or cnt == 0 else 1
        _unknown_failures[key] = (cnt, now + lock)
    return None, "Invalid username or password"


def user_from_api_key(session: Session, key: str) -> User | None:
    return session.scalar(select(User).where(User.api_key_hash == hash_api_key(key), User.active.is_(True)))


def has_role(user: User | None, role: str) -> bool:
    return user is not None and ROLES.index(user.role) >= ROLES.index(role)


def create_user(session: Session, username: str, password: str, role: str = "viewer", full_name: str | None = None,
                email: str | None = None) -> User:
    if role not in ROLES:
        raise ValueError(f"role must be one of {ROLES}")
    u = User(username=username, password_hash=hash_password(password), role=role, full_name=full_name, email=email)
    session.add(u)
    session.flush()
    return u


def audit(session: Session, user: User | str | None, action: str, target: str | None = None, detail: str | None = None):
    name = user.username if isinstance(user, User) else user
    session.add(AuditLog(username=name, action=action, target=target, detail=detail))
