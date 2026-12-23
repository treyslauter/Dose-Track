"""v0.14 routes: review queue, skin follow-ups, reports, protocol change workflow, physics surveys, sites,
technologist scorecard."""

from __future__ import annotations

import json
from datetime import date, datetime
from urllib.parse import quote_plus

from fastapi import Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth import audit, has_role
from ..models import (Alert, AppSetting, Device, PhysicsReport, PhysicsSurvey, ProtocolProposal, SiteSummary,
                      SkinFollowup, StandardProtocol, User)
from .deps import check_csrf, get_db, require, ui_user


def _go(path: str, msg: str = "") -> RedirectResponse:
    sep = "&" if "?" in path else "?"
    return RedirectResponse(path + (f"{sep}msg={quote_plus(msg)}" if msg else ""), status_code=303)


def _date(s: str | None) -> date | None:
    try:
        return datetime.strptime(s or "", "%Y-%m-%d").date()
    except ValueError:
        return None


def register(app, render, site_devices):  # noqa: C901 - one place for the v0.14 pages
    # ------------------------------------------------------------------ site switcher
    @app.post("/site", dependencies=[Depends(check_csrf)])
    def set_site(request: Request, site: str = Form(""), next: str = Form("/"), user: User = Depends(require("viewer")),
                 db: Session = Depends(get_db)):
        from ..sites import institutions

        request.session["site"] = site if site in institutions(db) else ""
        audit(db, user, "site_switch", None, site or "all")
        dest = next if next.startswith("/") and not next.startswith("//") else "/"
        return RedirectResponse(dest, status_code=303)

    # ------------------------------------------------------------------ technologist scorecard
    @app.get("/scorecard", response_class=HTMLResponse)
    def scorecard_page(request: Request, week: str = "", operator: str = "", msg: str = "",
                       user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import scorecard as SC

        wk = _date(week)
        is_phys = has_role(user, "physicist")
        ops = SC.operators(db) if is_phys or user.role == "technologist" else []
        if operator and is_phys:
            card = SC.scorecard(db, operator=operator, week=wk)
            who = operator
            audit(db, user, "scorecard_view", None, operator)
        elif is_phys and not operator:
            return render(request, "scorecard.html", user, card=None, ops=ops, who=None, msg=msg, team=True,
                          metrics=SC.METRICS)
        else:
            card = SC.scorecard(db, user=user, week=wk)
            who = user.full_name or user.username
        # this week's exams behind the numbers (the person's own exams only)
        from datetime import timedelta as _td

        exams = []
        if card:
            t0 = datetime.combine(card["week"], datetime.min.time())
            exams = [s for s in SC._studies(db, t0, t0 + _td(days=7))
                     if (SC.matches(user, s.operator) if not (operator and is_phys) else (s.operator or "").strip() == operator)]
            exams.sort(key=lambda s: s.study_datetime)
        return render(request, "scorecard.html", user, card=card, ops=ops, who=who, operator=operator, msg=msg,
                      team=False, metrics=SC.METRICS, exams=exams, has_repeat=SC.has_repeat,
                      my_names=user.operator_names or [], self_view=not (operator and is_phys))

    @app.post("/scorecard/names", dependencies=[Depends(check_csrf)])
    async def scorecard_names(request: Request, user: User = Depends(require("technologist")),
                              db: Session = Depends(get_db)):
        form = await request.form()
        names = [str(v).strip()[:80] for v in form.getlist("name") if str(v).strip()][:6]
        u = db.get(User, user.id)
        u.operator_names = names or None
        audit(db, user, "operator_names", None, "; ".join(names) or "cleared")
        return _go("/scorecard", "Saved the names you appear under")

    # ------------------------------------------------------------------ review queue
    @app.get("/review", response_class=HTMLResponse)
    def review_page(request: Request, sel: str = "", kind: str = "", msg: str = "",
                    user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import review

        rows = review.items(db, user.username, site_devices(request, db))
        counts = {}
        for r in rows:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        if kind:
            rows = [r for r in rows if r["kind"] == kind]
        return render(request, "review.html", user, rows=rows, sel=sel, kind=kind, counts=counts, msg=msg)

    @app.post("/review/alert/{aid}", dependencies=[Depends(check_csrf)])
    def review_alert(aid: int, outcome: str = Form(...), note: str = Form(""), next_key: str = Form(""),
                     user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import hygiene

        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        if outcome not in hygiene.OUTCOMES:
            return _go("/review", "Choose an outcome")
        if a.status == "open":
            if note.strip():
                stamp = f"[{datetime.now():%Y-%m-%d %H:%M} {user.username}] {note.strip()}"
                a.notes = f"{a.notes}\n{stamp}" if a.notes else stamp
            hygiene.close(db, a, "acknowledged", user.username, outcome, note.strip())
            audit(db, user, "alert_acknowledge", str(aid), f"review queue: {outcome}")
        return _go(f"/review?sel={quote_plus(next_key)}", f"Alert {aid} closed: {hygiene.OUTCOMES[outcome]}")

    # ------------------------------------------------------------------ skin follow-up
    @app.post("/alerts/{aid}/followup", dependencies=[Depends(check_csrf)])
    def followup_start(aid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import followup as FU

        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        f = FU.start(db, a, user.username)
        audit(db, user, "followup_start", str(f.id), f"alert {aid}")
        return RedirectResponse(f"/followups/{f.id}", status_code=303)

    @app.get("/followups", response_class=HTMLResponse)
    def followups_list(request: Request, status: str = "open", user: User = Depends(require("physicist")),
                       db: Session = Depends(get_db)):
        from .. import followup as FU

        q = select(SkinFollowup).order_by(SkinFollowup.created_at.desc())
        if status:
            q = q.where(SkinFollowup.status == status)
        rows = db.scalars(q.limit(300)).all()
        return render(request, "followups.html", user, rows=rows, status=status, next_due=FU.next_due,
                      findings=FU.FINDINGS)

    @app.get("/followups/{fid}", response_class=HTMLResponse)
    def followup_page(request: Request, fid: int, msg: str = "", user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from .. import followup as FU
        from ..letters import skin_band

        f = db.get(SkinFollowup, fid)
        if not f:
            raise HTTPException(404)
        audit(db, user, "followup_view", str(fid))
        return render(request, "followup.html", user, f=f, band=skin_band(f.psd_gy), findings=FU.FINDINGS,
                      methods=FU.METHODS, msg=msg, today=date.today().isoformat())

    @app.post("/followups/{fid}", dependencies=[Depends(check_csrf)])
    async def followup_save(request: Request, fid: int, user: User = Depends(require("physicist")),
                            db: Session = Depends(get_db)):
        from .. import followup as FU

        f = db.get(SkinFollowup, fid)
        if not f:
            raise HTTPException(404)
        form = await request.form()
        err = FU.update(f, form, user.username)
        if err:
            db.rollback()
            return _go(f"/followups/{fid}", err)
        audit(db, user, "followup_update", str(fid), f.status)
        return _go(f"/followups/{fid}", "Follow-up completed" if f.status == "complete" else "Saved")

    # ------------------------------------------------------------------ reports
    @app.get("/reports", response_class=HTMLResponse)
    def reports_page(request: Request, msg: str = "", user: User = Depends(require("physicist")),
                     db: Session = Depends(get_db)):
        from .. import reports as RP

        rows = db.scalars(select(PhysicsReport).order_by(PhysicsReport.period.desc(), PhysicsReport.kind,
                                                         PhysicsReport.revision.desc())).all()
        return render(request, "reports.html", user, rows=rows, title=RP.title, refs=RP.refs(db),
                      default_refs=RP.DEFAULT_REFS, prev_month=RP.previous_period("monthly"),
                      prev_year=RP.previous_period("annual"), msg=msg)

    @app.post("/reports/generate", dependencies=[Depends(check_csrf)])
    def reports_generate(request: Request, kind: str = Form(...), period: str = Form(...), site: str = Form(""),
                         user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import reports as RP

        try:
            if kind not in ("monthly", "annual"):
                raise ValueError
            RP.period_bounds(kind, period)
        except (ValueError, TypeError):
            return _go("/reports", "Give the period as YYYY-MM (monthly) or YYYY (annual)")
        rep = RP.generate(db, kind, period, site or "", user.username)
        audit(db, user, "report_generate", str(rep.id), f"{kind} {period} {site}")
        return RedirectResponse(f"/reports/{rep.id}", status_code=303)

    @app.post("/reports/refs", dependencies=[Depends(check_csrf)])
    async def reports_refs(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import reports as RP

        form = await request.form()
        vals = {k: str(form.get(k) or "").strip()[:300] for k in RP.DEFAULT_REFS if str(form.get(k) or "").strip()}
        row = db.get(AppSetting, "report_refs") or AppSetting(key="report_refs")
        row.value, row.updated_by, row.updated_at = json.dumps(vals), user.username, datetime.now()
        db.merge(row)
        audit(db, user, "report_refs", None, None)
        return _go("/reports", "References saved. They are used in the next draft or rebuild.")

    @app.post("/reports/drl-apply", dependencies=[Depends(check_csrf)])
    def reports_drl_apply(rid: int = Form(...), sp_id: int = Form(...), field: str = Form(...), value: float = Form(...),
                          user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import reports as RP

        rep = db.get(PhysicsReport, rid)
        if not rep:
            raise HTTPException(404)
        try:
            sp = RP.apply_drl(db, sp_id, field, value, rep.period, user.username)
        except ValueError as e:
            return _go(f"/reports/{rid}", str(e))
        audit(db, user, "drl_update", str(sp_id), f"{field}={value} from report {rid}")
        return _go(f"/reports/{rid}#drl", f"Reference level for {sp.name} updated")

    def _report_ctx(db, rep):
        from .. import reports as RP

        return dict(rep=rep, d=rep.data, title=RP.title(rep), charts=RP.charts(rep.data))

    @app.get("/reports/{rid}", response_class=HTMLResponse)
    def report_page(request: Request, rid: int, msg: str = "", user: User = Depends(require("physicist")),
                    db: Session = Depends(get_db)):
        rep = db.get(PhysicsReport, rid)
        if not rep:
            raise HTTPException(404)
        from markupsafe import Markup

        body = Markup(rep.html) if rep.status != "draft" else None
        return render(request, "report.html", user, body=body, msg=msg, **_report_ctx(db, rep))

    @app.get("/reports/{rid}/download")
    def report_download(rid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import reports as RP
        from .app import templates

        rep = db.get(PhysicsReport, rid)
        if not rep:
            raise HTTPException(404)
        body = rep.html if rep.status != "draft" else templates.get_template("_report_body.html").render(
            signing=False, **_report_ctx(db, rep))
        css = "body{font-family:sans-serif;max-width:980px;margin:24px auto;font-size:13px}table{border-collapse:collapse}" \
              "td,th{border:1px solid #ccc;padding:3px 6px;text-align:left}h2{border-bottom:1px solid #ccc}"
        html = f"<!doctype html><html><head><meta charset='utf-8'><title>{RP.title(rep)}</title><style>{css}</style>" \
               f"</head><body>{body}</body></html>"
        audit(db, user, "report_download", str(rid))
        fn = f"dosetrack-{rep.kind}-{rep.period}-r{rep.revision}{'-signed' if rep.status == 'signed' else '-draft'}.html"
        return Response(html, media_type="text/html", headers={"Content-Disposition": f'attachment; filename="{fn}"'})

    @app.post("/reports/{rid}", dependencies=[Depends(check_csrf)])
    def report_action(request: Request, rid: int, action: str = Form(...), comments: str = Form(""),
                      signer: str = Form(""), confirm: str = Form(""), user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from .. import reports as RP
        from .app import templates

        rep = db.get(PhysicsReport, rid)
        if not rep:
            raise HTTPException(404)
        if action == "comments":
            if rep.status != "draft":
                return _go(f"/reports/{rid}", "A signed report can't be changed. Rebuild to make a new revision.")
            rep.comments = comments.strip()[:8000] or None
            audit(db, user, "report_comments", str(rid))
            return _go(f"/reports/{rid}", "Comments saved")
        if action == "rebuild":
            new = RP.generate(db, rep.kind, rep.period, rep.site, user.username)
            if rep.status == "draft":
                new.comments = rep.comments
            audit(db, user, "report_rebuild", str(new.id))
            return _go(f"/reports/{new.id}", "Rebuilt from the current data")
        if action == "sign":
            names = {(user.full_name or "").strip().lower(), user.username.lower()} - {""}
            if signer.strip().lower() not in names:
                return _go(f"/reports/{rid}", "Type your full name (or user name) exactly to sign")
            if not confirm:
                return _go(f"/reports/{rid}", "Tick the box to confirm you reviewed the report")
            if rep.status != "draft":
                return _go(f"/reports/{rid}", "Only a draft can be signed")
            if comments.strip():
                rep.comments = comments.strip()[:8000]
            ctx = _report_ctx(db, rep)
            rep.signed_by, rep.signed_at = signer.strip(), datetime.now().replace(microsecond=0)
            html = templates.get_template("_report_body.html").render(signing=True, **ctx)
            rep.signed_by = rep.signed_at = None
            RP.sign(db, rep, html, f"{signer.strip()} ({user.username})")
            audit(db, user, "report_sign", str(rid), rep.sha256)
            return _go(f"/reports/{rid}", "Signed")
        raise HTTPException(400)

    # ------------------------------------------------------------------ protocol change workflow
    @app.get("/protocol-changes", response_class=HTMLResponse)
    def proposals_page(request: Request, status: str = "", msg: str = "", user: User = Depends(ui_user),
                       db: Session = Depends(get_db)):
        from .. import proposals as PP

        q = select(ProtocolProposal).order_by(ProtocolProposal.proposed_at.desc())
        if status:
            q = q.where(ProtocolProposal.status == status)
        rows = db.scalars(q.limit(300)).all()
        return render(request, "proposals.html", user, rows=rows, status=status, labels=PP.STATUS_LABELS, msg=msg)

    @app.get("/protocol-changes/{pid}", response_class=HTMLResponse)
    def proposal_page(request: Request, pid: str, device: str = "", protocol: str = "", msg: str = "",
                      user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import proposals as PP
        from .. import simulator as SIM

        if pid == "new":
            if not has_role(user, "physicist"):
                raise HTTPException(403)
            p = None
            dev = int(device) if device.isdigit() else None
            sp = int(protocol) if protocol.isdigit() else None
            base = PP.baseline_for(db, dev, sp) if sp else None
        else:
            p = db.get(ProtocolProposal, int(pid)) if pid.isdigit() else None
            if not p:
                raise HTTPException(404)
            if p.status == "implemented":
                PP.compare(db, p)
            dev, sp = p.device_id, p.standard_protocol_id
            base = SIM.Baseline(**p.baseline) if p.baseline else None
        devices = db.scalars(select(Device).where(Device.category == "CT").order_by(Device.id)).all()
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT",
                                                         StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.name)).all()
        return render(request, "proposal.html", user, p=p, base=base, dev=dev, sp=sp, devices=devices, stds=stds,
                      labels=PP.STATUS_LABELS, sim=SIM, msg=msg, today=date.today().isoformat())

    @app.post("/protocol-changes/save", dependencies=[Depends(check_csrf)])
    async def proposal_save(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import proposals as PP

        form = await request.form()
        pid = str(form.get("pid") or "")
        p = db.get(ProtocolProposal, int(pid)) if pid.isdigit() else None
        try:
            p = PP.create_or_update(db, p, form, user.username)
        except ValueError as e:
            db.rollback()
            dest = f"/protocol-changes/{pid}" if pid.isdigit() else \
                f"/protocol-changes/new?device={form.get('device_id') or ''}&protocol={form.get('standard_protocol_id') or ''}"
            return _go(dest, str(e))
        if form.get("submit"):
            PP.submit(p, user.username)
        audit(db, user, "proposal_save", str(p.id), p.status)
        return _go(f"/protocol-changes/{p.id}", "Sent for approval" if p.status == "submitted" else "Saved")

    @app.post("/protocol-changes/{pid}/action", dependencies=[Depends(check_csrf)])
    def proposal_action(pid: int, action: str = Form(...), comment: str = Form(""), radiologist: str = Form(""),
                        on: str = Form(""), user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import proposals as PP

        p = db.get(ProtocolProposal, pid)
        if not p:
            raise HTTPException(404)
        try:
            if action == "submit":
                PP.submit(p, user.username)
            elif action in ("approve", "reject"):
                PP.decide(p, user.username, user.role, action, comment, radiologist)
            elif action == "implement":
                d = _date(on)
                if not d:
                    raise ValueError("Give the date the change went live")
                PP.implement(db, p, user.username, d)
            elif action == "withdraw":
                if p.status in ("implemented", "verified"):
                    raise ValueError("A change that is live can't be withdrawn; log a new change instead")
                p.status = "withdrawn"
                PP._log(p, user.username, "withdrawn")
            elif action == "compare":
                PP.compare(db, p)
            else:
                raise HTTPException(400)
        except ValueError as e:
            return _go(f"/protocol-changes/{pid}", str(e))
        audit(db, user, f"proposal_{action}", str(pid), comment[:300] or None)
        return _go(f"/protocol-changes/{pid}", PP.STATUS_LABELS.get(p.status, p.status))

    # ------------------------------------------------------------------ physics surveys
    @app.get("/surveys", response_class=HTMLResponse)
    def surveys_page(request: Request, device: str = "", sid: str = "", msg: str = "", user: User = Depends(ui_user),
                     db: Session = Depends(get_db)):
        from .. import surveys as SV

        units = SV.unit_status(db, device_ids=site_devices(request, db))
        chosen = db.get(Device, int(device)) if device.isdigit() else None
        hist = [u for u in units if chosen and u["device"].id == chosen.id]
        edit = db.get(PhysicsSurvey, int(sid)) if sid.isdigit() else None
        return render(request, "surveys.html", user, units=units, chosen=chosen, hist=hist[0] if hist else None,
                      q=SV.QUANTITIES, tol=SV.tolerances(db), msg=msg, edit=edit, today=date.today().isoformat())

    @app.post("/surveys/save", dependencies=[Depends(check_csrf)])
    async def surveys_save(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import surveys as SV

        form = await request.form()
        dev = db.get(Device, int(form.get("device_id") or 0)) if str(form.get("device_id") or "").isdigit() else None
        if not dev:
            return _go("/surveys", "Choose the unit")
        d = _date(str(form.get("survey_date") or ""))
        if not d or d > date.today():
            return _go(f"/surveys?device={dev.id}", "Give the survey date (not in the future)")
        try:
            rows = SV.parse_measurements(form)
        except ValueError as e:
            return _go(f"/surveys?device={dev.id}", str(e))
        s = PhysicsSurvey(device_id=dev.id, survey_date=d, kind=str(form.get("kind") or "annual")[:16],
                          surveyor=str(form.get("surveyor") or user.full_name or user.username)[:128],
                          measurements=rows, notes=str(form.get("notes") or "").strip()[:4000] or None,
                          created_by=user.username)
        db.add(s)
        db.flush()
        s.device = dev
        s.result = SV.evaluate(db, s)
        applied = SV.apply_factors(s) if form.get("apply") and dev.category == "XA" else []
        audit(db, user, "survey_save", str(s.id), s.result["status"])
        msg = {"ok": "Survey saved: within tolerance", "drift": "Survey saved: drift flagged",
               "out_of_tolerance": "Survey saved: OUT OF TOLERANCE"}[s.result["status"]]
        if applied:
            msg += ". Correction factors applied: " + ", ".join(applied)
        return _go(f"/surveys?device={dev.id}", msg)

    @app.post("/surveys/{sid}/apply", dependencies=[Depends(check_csrf)])
    def surveys_apply(sid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import surveys as SV

        s = db.get(PhysicsSurvey, sid)
        if not s:
            raise HTTPException(404)
        done = SV.apply_factors(s)
        audit(db, user, "survey_apply", str(sid), ", ".join(done))
        return _go(f"/surveys?device={s.device_id}", ("Applied: " + ", ".join(done)) if done else
                   "Nothing to apply (only fluoroscopy Ka,r and KAP factors are used)")

    @app.post("/surveys/tolerances", dependencies=[Depends(check_csrf)])
    async def surveys_tol(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        form = await request.form()
        for k in ("kar", "kap", "ctdivol", "drift"):
            try:
                v = float(form.get(k) or "") / 100
            except ValueError:
                continue
            if 0 < v < 1:
                db.merge(AppSetting(key=f"survey_tol_{k}", value=str(v), updated_by=user.username,
                                    updated_at=datetime.now()))
        audit(db, user, "survey_tolerances", None, None)
        return _go("/surveys", "Tolerances saved")

    # ------------------------------------------------------------------ sites roll-up
    @app.get("/sites", response_class=HTMLResponse)
    def sites_page(request: Request, msg: str = "", user: User = Depends(require("physicist")),
                   db: Session = Depends(get_db)):
        from .. import sites as ST

        return render(request, "sites.html", user, r=ST.rollup(db), local=ST.institutions(db), msg=msg)

    @app.post("/sites/import", dependencies=[Depends(check_csrf)])
    async def sites_import(request: Request, site_label: str = Form(""), file: UploadFile = File(...),
                           user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import sites as ST

        data = await file.read(ST.MAX_IMPORT_BYTES + 1)
        try:
            row = ST.import_summary(db, data, site_label, user.username)
        except ST.ImportError_ as e:
            return _go("/sites", str(e))
        audit(db, user, "site_summary_import", str(row.id), f"{row.site_label} {row.month} {row.sha256[:12]}")
        return _go("/sites", f"Imported {row.site_label}, {row.month}")

    @app.post("/sites/{sid}/remove", dependencies=[Depends(check_csrf)])
    def sites_remove(sid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        row = db.get(SiteSummary, sid)
        if row:
            audit(db, user, "site_summary_remove", str(sid), f"{row.site_label} {row.month}")
            db.delete(row)
        return _go("/sites", "Removed")
