"""v0.15 routes: scanner data check, code aliases, re-reading saved reports, report contents per study."""

from __future__ import annotations

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import audit
from ..models import Device, ReportCode, ReportTree, Study, User
from .deps import check_csrf, get_db, require, ui_user
from .workflow import _go


def register(app, render):  # noqa: C901
    @app.get("/system/scanners", response_class=HTMLResponse)
    def scanners_page(request: Request, msg: str = "", user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from .. import coverage, reparse

        reps = coverage.all_reports(db)
        from ..screenocr import tesseract_path

        return render(request, "scanners.html", user, reps=reps, msg=msg, status=dict(reparse.STATUS),
                      screen_units=coverage.screen_only_units(db), tesseract=bool(tesseract_path()))

    @app.get("/system/scanners/{did}", response_class=HTMLResponse)
    def scanner_detail(request: Request, did: int, msg: str = "", user: User = Depends(require("physicist")),
                       db: Session = Depends(get_db)):
        from .. import codealias, coverage, reparse

        dev = db.get(Device, did)
        if dev is None:
            raise HTTPException(404)
        r = coverage.device_report(db, dev)
        flagged = [st for st in db.scalars(select(Study).where(Study.device_id == did)
                                           .order_by(Study.study_datetime.desc()).limit(400)) if st.data_issues][:25]
        aliases = {(a.get("scheme", "") or "?") + ":" + a["code"]: a for a in codealias.load(db)}
        targets = [t for t in codealias.TARGETS if t[3] in ("", r["modality"] if r["modality"] != "DX" else "XA")]
        return render(request, "scanner_detail.html", user, r=r, flagged=flagged, msg=msg, aliases=aliases,
                      targets=targets, target_label=codealias.TARGET_LABEL, status=dict(reparse.STATUS))

    @app.get("/system/codes", response_class=HTMLResponse)
    def codes_page(request: Request, modality: str = "", msg: str = "", user: User = Depends(require("physicist")),
                   db: Session = Depends(get_db)):
        from .. import codealias, reparse

        q = select(ReportCode).order_by(ReportCode.modality, ReportCode.key.like("PRIV:%"), ReportCode.key)
        if modality in ("CT", "XA", "DX"):
            q = q.where(ReportCode.modality == modality)
        codes = db.scalars(q).all()
        devs = {d.id: d for d in db.scalars(select(Device))}
        aliases = codealias.load(db)
        amap = {(a.get("scheme", "") or "?") + ":" + a["code"]: a for a in aliases}
        return render(request, "codes.html", user, codes=codes, devs=devs, aliases=aliases, amap=amap,
                      targets=codealias.TARGETS, target_label=codealias.TARGET_LABEL, modality=modality, msg=msg,
                      status=dict(reparse.STATUS))

    @app.post("/system/aliases", dependencies=[Depends(check_csrf)])
    def alias_add(key: str = Form(...), target: str = Form(...), meaning: str = Form(""), note: str = Form(""),
                  back: str = Form("/system/codes"), reread: str = Form(""),
                  user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import codealias, reparse

        dest = back if back.startswith("/system/") else "/system/codes"
        try:
            item = codealias.add(db, key, target, meaning, note, user.username)
        except ValueError as e:
            return _go(dest, str(e))
        audit(db, user, "code_alias_add", None, f"{key} -> {target} ({codealias.TARGET_LABEL.get(target)})")
        msg = f"{key} now reads as {codealias.TARGET_LABEL[target]} in new reports."
        if reread:
            db.commit()
            devs = reparse.devices_with_code(db, key)
            if reparse.start_background(devs or None, user.username):
                msg += " Re-reading saved reports from the scanners that send it."
            else:
                msg += " A re-read is already running; start another when it finishes."
        return _go(dest, msg)

    @app.post("/system/aliases/remove", dependencies=[Depends(check_csrf)])
    def alias_remove(key: str = Form(...), back: str = Form("/system/codes"),
                     user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import codealias

        codealias.remove(db, key, user.username)
        audit(db, user, "code_alias_remove", None, key)
        return _go(back if back.startswith("/system/") else "/system/codes",
                   f"Alias for {key} removed. Re-read saved reports to apply it to past exams.")

    @app.post("/system/reparse", dependencies=[Depends(check_csrf)])
    def reparse_start(device_id: int = Form(0), back: str = Form("/system/scanners"),
                      user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import reparse

        ok = reparse.start_background([device_id] if device_id else None, user.username)
        audit(db, user, "reparse_start", None, f"device {device_id or 'all'}")
        return _go(back if back.startswith("/system/") else "/system/scanners",
                   "Re-reading saved reports in the background. Refresh to see progress." if ok
                   else "A re-read is already running.")

    @app.get("/system/reparse/status")
    def reparse_status(user: User = Depends(require("physicist"))):
        from .. import reparse

        return JSONResponse(dict(reparse.STATUS))

    @app.get("/studies/{sid}/report", response_class=HTMLResponse)
    def study_report_tree(request: Request, sid: int, user: User = Depends(require("physicist")),
                          db: Session = Depends(get_db)):
        from ..rdsr.parser import KNOWN_CODES

        st = db.get(Study, sid)
        if st is None:
            raise HTTPException(404)
        trees = db.scalars(select(ReportTree).where(ReportTree.study_id == sid).order_by(ReportTree.id)).all()
        audit(db, user, "report_tree_view", None, str(sid))
        return render(request, "report_tree.html", user, s=st, trees=trees, known=KNOWN_CODES)
