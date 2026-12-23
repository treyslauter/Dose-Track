"""Dose screen pages (v0.16): draw a template on a screen, review and confirm values read by OCR."""

from __future__ import annotations

import json

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import audit
from ..models import DoseScreen, ScreenTemplate, Study, User
from .deps import check_csrf, get_db, require
from .workflow import _go

STATUS_LABEL = {"needs_template": "needs a template", "needs_review": "needs review", "read": "read, unconfirmed",
                "confirmed": "confirmed", "rejected": "rejected", "expired": "image expired"}


def _clean_regions(raw: str, modality: str) -> list[dict]:
    from ..screenocr import FIELDS

    try:
        items = json.loads(raw or "[]")
    except ValueError as e:
        raise HTTPException(400, "Boxes could not be read") from e
    out = []
    for r in items if isinstance(items, list) else []:
        f = r.get("field")
        if f not in FIELDS:
            continue
        spec = FIELDS[f]
        unit = r.get("unit") if r.get("unit") in spec["units"] else next(iter(spec["units"]))
        try:
            box = {k: min(max(float(r[k]), 0.0), 1.0) for k in ("x", "y", "w", "h")}
        except (KeyError, TypeError, ValueError):
            continue
        if box["w"] < 0.003 or box["h"] < 0.003:
            continue
        out.append({"field": f, "kind": spec["kind"], "unit": unit, **{k: round(v, 5) for k, v in box.items()}})
    return out


def register(app, render):  # noqa: C901
    def _screen(db: Session, sid: int) -> DoseScreen:
        scr = db.get(DoseScreen, sid)
        if scr is None:
            raise HTTPException(404)
        return scr

    @app.get("/screens", response_class=HTMLResponse)
    def screens_list(request: Request, status: str = "", msg: str = "", user: User = Depends(require("physicist")),
                     db: Session = Depends(get_db)):
        from .. import screenocr

        q = select(DoseScreen).order_by(DoseScreen.received_at.desc()).limit(300)
        if status == "open":
            q = q.where(DoseScreen.status.in_(("needs_template", "needs_review")))
        elif status in STATUS_LABEL:
            q = q.where(DoseScreen.status == status)
        rows = db.scalars(q).all()
        studies = {st.id: st for st in db.scalars(select(Study).where(
            Study.id.in_([r.study_id for r in rows if r.study_id])))} if rows else {}
        tpls = db.scalars(select(ScreenTemplate).order_by(ScreenTemplate.label)).all()
        return render(request, "screens.html", user, rows=rows, studies=studies, tpls=tpls, status=status, msg=msg,
                      counts=screenocr.counts(db), labels=STATUS_LABEL, layout_label=screenocr.layout_label,
                      tesseract=bool(screenocr.tesseract_path()))

    @app.get("/screens/{sid}/image")
    def screen_image(sid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..screenocr import load_image, png_bytes

        img = load_image(_screen(db, sid))
        if img is None:
            raise HTTPException(404, "The image is no longer kept (confirmed or expired)")
        return Response(png_bytes(img), media_type="image/png",
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})

    @app.get("/screens/{sid}/template", response_class=HTMLResponse)
    def template_editor(request: Request, sid: int, user: User = Depends(require("physicist")),
                        db: Session = Depends(get_db)):
        from ..screenocr import FIELDS, layout_label

        scr = _screen(db, sid)
        tpl = db.scalar(select(ScreenTemplate).where(ScreenTemplate.layout_key == scr.layout_key))
        fields = {k: {"label": v["label"], "kind": v["kind"], "units": list(v["units"]), "mod": v["mod"], "order": i}
                  for i, (k, v) in enumerate(FIELDS.items())}
        return render(request, "screen_template.html", user, scr=scr, tpl=tpl, fields=fields,
                      label=layout_label(scr.layout_key))

    @app.post("/screens/{sid}/test", dependencies=[Depends(check_csrf)])
    def template_test(sid: int, regions: str = Form("[]"), modality: str = Form("CT"),
                      user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..screenocr import check_complete, load_image, read_regions

        scr = _screen(db, sid)
        img = load_image(scr)
        if img is None:
            return JSONResponse({"error": "The image is no longer kept"}, status_code=410)
        mod = modality if modality in ("CT", "XA") else scr.modality
        regs = _clean_regions(regions, mod)
        try:
            readings = read_regions(img, regs, None, with_crops=True)
        except Exception as e:  # noqa: BLE001
            return JSONResponse({"error": str(e)}, status_code=500)
        return {"readings": readings, "problems": check_complete(mod, readings)}

    @app.post("/screens/{sid}/template", dependencies=[Depends(check_csrf)])
    def template_save(sid: int, regions: str = Form("[]"), modality: str = Form("CT"), label: str = Form(""),
                      user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..screenocr import layout_label, reread_layout

        scr = _screen(db, sid)
        mod = modality if modality in ("CT", "XA") else scr.modality
        regs = _clean_regions(regions, mod)
        if not regs:
            return _go(f"/screens/{sid}/template", "Draw at least one box before saving")
        tpl = db.scalar(select(ScreenTemplate).where(ScreenTemplate.layout_key == scr.layout_key))
        new = tpl is None
        if new:
            tpl = ScreenTemplate(layout_key=scr.layout_key, created_by=user.username, reads=0, corrected=0, failed=0)
            db.add(tpl)
        tpl.label = (label or layout_label(scr.layout_key))[:128]
        tpl.modality, tpl.regions = mod, regs
        db.query(DoseScreen).filter(DoseScreen.layout_key == scr.layout_key).update(
            {DoseScreen.modality: mod}, synchronize_session=False)
        db.flush()
        db.refresh(scr)
        audit(db, user, "screen_template_" + ("add" if new else "edit"), tpl.label,
              ", ".join(f"{r['field']} [{r['unit']}]" for r in regs))
        n = reread_layout(db, tpl)
        db.flush()
        db.refresh(scr)
        return _go(f"/screens/{sid}", f"Template saved with {len(regs)} boxes; {n} waiting screen(s) of this layout "
                                      "read. Check the values and confirm.")

    @app.get("/screens/{sid}", response_class=HTMLResponse)
    def screen_review(request: Request, sid: int, msg: str = "", user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from ..screenocr import FIELDS, layout_label

        scr = _screen(db, sid)
        tpl = db.get(ScreenTemplate, scr.template_id) if scr.template_id else db.scalar(
            select(ScreenTemplate).where(ScreenTemplate.layout_key == scr.layout_key))
        study = db.get(Study, scr.study_id) if scr.study_id else None
        nxt = db.scalar(select(DoseScreen.id).where(DoseScreen.id != sid, DoseScreen.image_path.is_not(None),
                                                    DoseScreen.status.in_(("needs_review", "read")))
                        .order_by(DoseScreen.status != "needs_review", DoseScreen.received_at))
        by_field = {r["field"]: r for r in (scr.readings or [])}
        extra_fields = [(k, v) for k, v in FIELDS.items() if v["mod"] == scr.modality and k not in by_field]
        return render(request, "screen_review.html", user, scr=scr, tpl=tpl, study=study, msg=msg, nxt=nxt,
                      labels=STATUS_LABEL, label=layout_label(scr.layout_key), fields=FIELDS,
                      extra_fields=extra_fields, regions=(tpl.regions if tpl else []) or [])

    @app.post("/screens/{sid}/confirm", dependencies=[Depends(check_csrf)])
    async def screen_confirm(request: Request, sid: int, user: User = Depends(require("physicist")),
                             db: Session = Depends(get_db)):
        from ..screenocr import FIELDS, confirm, parse_number, parse_time

        scr = _screen(db, sid)
        if scr.status in ("confirmed", "rejected"):
            return _go(f"/screens/{sid}", "Already " + scr.status)
        form = await request.form()
        edited: dict[str, list[float]] = {}
        for k, v in form.items():
            if not k.startswith("val_"):
                continue
            f = k[4:]
            if f not in FIELDS:
                continue
            vals = []
            for tok in str(v).replace(";", " ").split():
                x = parse_time(tok) if (FIELDS[f]["store"] == "s" and ":" in tok) else parse_number(tok)
                if x is None:
                    return _go(f"/screens/{sid}", f"Could not read '{tok}' for {FIELDS[f]['label']}")
                vals.append(x)
            if vals or any(r["field"] == f for r in scr.readings or []):
                edited[f] = vals
        res = confirm(db, scr, edited, user.username)
        if not res["ok"]:
            return _go(f"/screens/{sid}", res["msg"])
        audit(db, user, "dose_screen_confirm", f"screen {sid}", res["msg"])
        nxt = form.get("next_id")
        if nxt and str(nxt).isdigit():
            return _go(f"/screens/{nxt}", res["msg"])
        return _go(f"/studies/{res['study_id']}" if res.get("study_id") else "/screens", res["msg"])

    @app.post("/screens/{sid}/reject", dependencies=[Depends(check_csrf)])
    def screen_reject(sid: int, why: str = Form(""), user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from ..screenocr import reject

        scr = _screen(db, sid)
        reject(db, scr, user.username, why.strip()[:200])
        audit(db, user, "dose_screen_reject", f"screen {sid}", why[:200])
        return _go("/screens?status=open", "Screen rejected and its image deleted")

    @app.post("/screens/{sid}/reread", dependencies=[Depends(check_csrf)])
    def screen_reread(sid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..screenocr import read_screen

        scr = _screen(db, sid)
        tpl = db.scalar(select(ScreenTemplate).where(ScreenTemplate.layout_key == scr.layout_key))
        if tpl is None:
            return _go(f"/screens/{sid}/template", "This layout has no template yet")
        _, msg = read_screen(db, scr, tpl)
        return _go(f"/screens/{sid}", msg)

    @app.post("/screens/templates/{tid}/delete", dependencies=[Depends(check_csrf)])
    def template_delete(tid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        tpl = db.get(ScreenTemplate, tid)
        if tpl is None:
            raise HTTPException(404)
        audit(db, user, "screen_template_delete", tpl.label, None)
        db.query(DoseScreen).filter(DoseScreen.template_id == tid).update({DoseScreen.template_id: None},
                                                                          synchronize_session=False)
        db.delete(tpl)
        return _go("/screens", "Template deleted; new screens of that layout will wait for a new template")
