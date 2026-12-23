"""FastAPI dependencies: DB session, current user, role checks, CSRF."""

from __future__ import annotations

import secrets
import time
from typing import Iterator

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..auth import has_role, user_from_api_key
from ..db import SessionLocal
from ..models import User


class LoginRequired(Exception):
    pass


def get_db() -> Iterator[Session]:
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def _resolve_user(request: Request, db: Session) -> User | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        from .. import consult

        u = user_from_api_key(db, auth.split(" ", 1)[1].strip())
        if u is not None and consult.access_problem(u, consult.client_ip(request)):
            return None
        return u
    uid = request.session.get("user_id")
    if uid:
        from .. import consult

        u = db.get(User, uid)
        if not (u and u.active):
            return None
        now = int(time.time())
        idle = consult.idle_minutes(u) * 60  # v0.17: consultants are signed out sooner
        if idle and now - int(request.session.get("seen", 0)) > idle:
            request.session.clear()
            return None
        if consult.access_problem(u, consult.client_ip(request)):  # end date passed, or not on the VPN
            request.session.clear()
            return None
        request.session["seen"] = now
        if u.role == consult.CONSULTANT and request.method == "GET":
            from ..auth import audit

            q = request.url.query
            audit(db, u, "consultant_view", (request.url.path + ("?" + q if q else ""))[:128])
        return u
    return None


def ui_user(request: Request, db: Session = Depends(get_db)) -> User:
    u = _resolve_user(request, db)
    if u is None:
        raise LoginRequired()
    return u


def api_user(request: Request, db: Session = Depends(get_db)) -> User:
    u = _resolve_user(request, db)
    if u is None:
        raise HTTPException(401, "Authentication required (session or 'Authorization: Bearer <api key>')")
    return u


def require(role: str):
    def dep(user: User = Depends(ui_user)) -> User:
        if not has_role(user, role):
            raise HTTPException(403, f"Requires the {role} role")
        return user

    return dep


def require_api(role: str):
    def dep(user: User = Depends(api_user)) -> User:
        if not has_role(user, role):
            raise HTTPException(403, f"Requires the {role} role")
        return user

    return dep


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["csrf"] = tok
    return tok


async def check_csrf(request: Request) -> None:
    form = await request.form()
    if not secrets.compare_digest(str(form.get("csrf", "")), request.session.get("csrf", "") or "-"):
        raise HTTPException(400, "Form expired or invalid (CSRF). Reload the page and try again.")
