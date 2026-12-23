"""v0.17 routes (One Physics edition): consultant sites overview and the opt-in de-identified digest."""

from __future__ import annotations


from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import consult as C
from ..auth import audit
from ..config import get_settings
from ..models import AuditLog, ConsultDigest, User
from .deps import check_csrf, get_db, require


def register(app, render):  # noqa: C901 - one place for the consulting pages
    @app.get("/consult", response_class=HTMLResponse)
    def consult_home(request: Request, days: int = 7, user: User = Depends(require("physicist")),
                     db: Session = Depends(get_db)):
        days = days if days in (1, 7, 30, 90) else 7
        ov = C.overview(db, days=days)
        return render(request, "consult.html", user, ov=ov, trend=C.weekly_trend(db), days=days,
                      digest=C.digest_config(db), allowed=get_settings().consult_digest_allowed)

    @app.get("/consult/go")
    def consult_go(request: Request, site: str = "", next: str = "/review", user: User = Depends(require("physicist")),
                   db: Session = Depends(get_db)):
        """Switch the header site to one hospital, then open a page (local paths only)."""
        from ..sites import institutions

        request.session["site"] = site if site in institutions(db) else ""
        audit(db, user, "site_switch", None, site or "all")
        safe = next if next.startswith("/") and not next.startswith("//") else "/review"
        return RedirectResponse(safe, status_code=303)

    # ------------------------------------------------------------------ hospital's controls
    @app.get("/system/consult", response_class=HTMLResponse)
    def consult_admin(request: Request, msg: str = "", err: str = "", user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        cfg = C.digest_config(db)
        consultants = db.scalars(select(User).where(User.role == C.CONSULTANT).order_by(User.username)).all()
        names = [u.username for u in consultants]
        activity = db.scalars(select(AuditLog).where(AuditLog.username.in_(names or ["-"]))
                              .order_by(AuditLog.id.desc()).limit(200)).all()
        digests = db.scalars(select(ConsultDigest).order_by(ConsultDigest.id.desc()).limit(50)).all()
        preview = C.build_digest(db, cfg, exact=True)
        s = get_settings()
        return render(request, "consult_admin.html", user, cfg=cfg, consultants=consultants, activity=activity,
                      digests=digests, preview=preview, weekdays=C.WEEKDAYS, msg=msg, err=err, s=s,
                      can_edit=user.role == "admin")

    @app.post("/system/consult/digest", dependencies=[Depends(check_csrf)])
    def consult_digest_save(request: Request, enabled: str = Form(""), frequency: str = Form("weekly"),
                            weekday: int = Form(0), hour: int = Form(7), recipients: str = Form(""),
                            pseudonymise_scanners: str = Form(""), max_items: int = Form(10),
                            link_base: str = Form(""), user: User = Depends(require("admin")),
                            db: Session = Depends(get_db)):
        try:
            cfg = C.save_digest_config(db, dict(enabled=bool(enabled), frequency=frequency, weekday=weekday, hour=hour,
                                                recipients=recipients, pseudonymise_scanners=bool(pseudonymise_scanners),
                                                max_items=max_items, link_base=link_base), user.username)
        except ValueError as e:
            return RedirectResponse(f"/system/consult?err={e}", status_code=303)
        audit(db, user, "consult_digest_settings", None,
              f"{'on' if cfg['enabled'] else 'off'} {cfg['frequency']} to {cfg['recipients'] or '-'}")
        return RedirectResponse("/system/consult?msg=Digest settings saved", status_code=303)

    @app.post("/system/consult/send", dependencies=[Depends(check_csrf)])
    def consult_digest_send(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
        try:
            rec = C.send_digest(db, f"manual:{user.username}")
        except PermissionError as e:
            return RedirectResponse(f"/system/consult?err={e}", status_code=303)
        if rec.sent:
            return RedirectResponse(f"/system/consult?msg=Digest #{rec.id} sent to {rec.recipients}", status_code=303)
        return RedirectResponse(f"/system/consult?err=Digest #{rec.id} could not be sent: {rec.error}", status_code=303)

    @app.get("/system/consult/digest/{did}", response_class=HTMLResponse)
    def consult_digest_view(request: Request, did: int, user: User = Depends(require("physicist")),
                            db: Session = Depends(get_db)):
        rec = db.get(ConsultDigest, did)
        if rec is None:
            raise HTTPException(404)
        return render(request, "consult_digest.html", user, d=rec)
