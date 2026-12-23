"""Web application: HTML UI + JSON API (FastAPI)."""

from __future__ import annotations

import csv
import io
import json
import re
import logging
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from ..organdose import sorted_organs
from sqlalchemy import or_, func, select
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from .. import BRAND_ICON, BRAND_LOGO, BRAND_NAME, __version__
from ..alerts import DEFAULT_RULES, METRICS, SEVERITIES, fmt, metric_choices, reevaluate_all
from ..auth import ROLES, audit, create_user, has_role, new_api_key
from ..auth import login as login_user
from ..config import get_settings
from ..db import create_all
from ..ingest import ingest_bytes
from ..models import (Alert, AlertRule, AuditLog, Dashboard, Device, FleetSignal, GeneratedDocument, LetterTemplate, PacsQuery,
                      Patient, ProtocolChange, ProtocolMapping, ReceivedObject, RegistryBenchmark, ScannerProtocol,
                      SkinDoseMap, StandardProtocol, Study, User)
from sqlalchemy.orm import joinedload
from ..queries import dashboard_stats, patient_history, protocol_stats, study_query
from .api import router as api_router
from .deps import LoginRequired, check_csrf, csrf_token, get_db, require, ui_user

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.filters["fmt"] = fmt
templates.env.globals["METRICS"] = METRICS
templates.env.globals["version"] = __version__
templates.env.globals["brand"] = get_settings().brand_name or BRAND_NAME
# a renamed product shows its own name as text instead of the One Physics logo
templates.env.globals.update(brand_logo="" if get_settings().brand_name else BRAND_LOGO, brand_icon=BRAND_ICON)
templates.env.globals["has_role"] = has_role
templates.env.globals["now"] = datetime.now


def _reason_order(a, username=None):
    from sqlalchemy.orm import object_session

    from ..tech import REASONS, rank_reasons

    sess = object_session(a)
    return rank_reasons(sess, a, username) if sess is not None else [(k, 0) for k in REASONS]


templates.env.globals["reason_order"] = _reason_order
from ..tech import SHORT as _REASON_SHORT  # noqa: E402

templates.env.globals["reason_short"] = _REASON_SHORT
from ..anatomy import centering_flag as _cflag, centering_text as _ctext  # noqa: E402
from ..phantom import CREDIT as _phantom_credit  # noqa: E402

templates.env.globals["phantom_credit"] = _phantom_credit

templates.env.globals["centering_flag"] = _cflag
templates.env.globals["centering_text"] = _ctext
templates.env.tests["centering_off"] = lambda st: _cflag(st) is not None


def _min(v):
    return None if v is None else v / 60.0


templates.env.filters["minutes"] = _min


def _fromjson(v):
    import json

    try:
        return json.loads(v) if v else None
    except ValueError:
        return None


templates.env.filters["fromjson"] = _fromjson


def _local_back(request) -> str:
    """Same-site path of the referring page (never an outside address)."""
    from urllib.parse import urlsplit

    u = urlsplit(request.headers.get("referer") or "")
    return (u.path or "/") + (("?" + u.query) if u.query else "") if u.path.startswith("/") else "/"


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None


def _default_organ_method(db) -> str:
    from ..organdose import default_method

    return default_method(db)


def _organ_labels() -> dict:
    from ..organdose import ORGAN_LABELS
    from ..organdose_size import EXTRA_LABELS

    return {**ORGAN_LABELS, **EXTRA_LABELS}


def _health_banner(user: User | None) -> list:
    if user is None or not has_role(user, "physicist"):
        return []
    try:
        from ..db import session_scope
        from ..health import LABELS, problems

        with session_scope() as s:
            return [(h.status, LABELS.get(h.name, h.name)) for h in problems(s)]
    except Exception:  # the banner must never break a page
        return []


_SITE_CACHE: dict = {"t": 0.0, "v": []}


def _site_list() -> list[str]:
    """Hospitals on this server (from the scanners' Institution Name), cached for a minute."""
    if time.time() - _SITE_CACHE["t"] > 60:
        try:
            from ..db import session_scope
            from ..sites import institutions

            with session_scope() as s:
                _SITE_CACHE["v"] = institutions(s)
        except Exception:
            _SITE_CACHE["v"] = []
        _SITE_CACHE["t"] = time.time()
    return _SITE_CACHE["v"]


def _site_devices(request: Request, db) -> list[int] | None:
    """Device ids of the site chosen in the header switcher, or None for all sites."""
    from ..sites import device_ids

    site = request.session.get("site") or ""
    return device_ids(db, site) if site else None


def render(request: Request, name: str, user: User | None, **ctx):
    ctx.update(request=request, user=user, csrf=csrf_token(request), path=request.url.path,
               health_problems=_health_banner(user), site=request.session.get("site") or "",
               site_list=_site_list() if user else [])
    return templates.TemplateResponse(request, name, ctx)


_SHOW_ORGANS = ("brain", "eye_lens", "thyroid", "lung", "breast", "heart", "liver", "stomach", "kidneys", "colon",
                "bladder", "prostate", "uterus", "ovaries", "testes")


def _scan_json(st: Study) -> dict:
    """Everything the scan-range panel draws: outline, organs, series ranges (cm below the vertex)."""
    from .. import anatomy, phantom
    from ..organdose import ORGAN_LABELS, organ_extents

    sex = (st.patient.sex or "").upper()[:1] if st.patient else ""
    sx = sex if sex in ("M", "F") else "M"
    height = st.patient_height_m * 100 if st.patient_height_m else None
    hs = anatomy.height_scale(height, sex)
    anat = st.anatomy or {}
    loc = st.localizer or {}
    pics = []
    pvz = anatomy.picture_vertex_z(st)
    if pvz is not None:
        pics = [{"view": p.view, "url": f"/studies/{st.id}/localizer/{p.view}", "top": round((pvz - p.z_top_mm) / 10, 2),
                 "bottom": round((pvz - p.z_bottom_mm) / 10, 2), "left": p.left_mm / 10, "width": p.width_mm / 10}
                for p in st.localizer_images]
    ext = organ_extents(sx, hs)
    organs = [[k, ORGAN_LABELS.get(k, k), round(ext[k][0], 1), round(ext[k][1], 1)] for k in _SHOW_ORGANS if k in ext]
    series = []
    for i, ev in enumerate(st.events):
        if ev.range_start_cm is None and ev.range_start_auto_cm is None:
            continue
        series.append({"id": ev.id, "label": ev.protocol or f"Series {i + 1}", "ctdi": ev.ctdivol_mgy,
                       "monitoring": bool(ev.is_monitoring), "start": ev.range_start_cm, "end": ev.range_end_cm,
                       "auto_start": ev.range_start_auto_cm, "auto_end": ev.range_end_auto_cm})
    return {"height_cm": height, "height_source": st.height_source or ("dicom" if height else None),
            "hs": round(hs, 3), "sex": sex or None, "body_cm": round((height or anatomy.ref_height(sex)), 1),
            "confidence": anat.get("confidence"), "method": anat.get("method"), "manual": bool(anat.get("manual")),
            "log": list(reversed(anat.get("log") or []))[:8], "pictures": pics,
            "landmark": anat.get("vertex_z_mm") is not None, "measured_view": loc.get("view"),
            "phantom": phantom.for_display(sx), "organs": organs, "series": series,
            "centering": st.centering, "centering_text": anatomy.centering_text(st),
            "centering_flag": anatomy.centering_flag(st),
            "mis_factor": anatomy.miscentering_factor((st.centering or {}).get("radial_cm"))}


def create_app(with_scp: bool = False) -> FastAPI:
    s = get_settings()
    if s.secret_key == "change-me-in-production":
        log.warning("DOSETRACK_SECRET_KEY is not set: sessions are signed with a public default key. "
                    "Set it before using real patient data.")

    @asynccontextmanager
    async def lifespan(_app):
        from ..egress import install as egress_guard
        from ..logsetup import install_file_log

        egress_guard()
        install_file_log()
        create_all()
        servers = []
        if with_scp:
            from ..pacs import start_poller
            from ..scp import start_listeners

            servers = start_listeners()
            start_poller()
        from ..fleet import start_drift_checker

        start_drift_checker()
        from ..hygiene import backfill, start_digest_scheduler

        try:
            from ..db import session_scope as _ss

            with _ss() as _s:
                backfill(_s)
        except Exception:  # pragma: no cover - never block start-up
            log.exception("Alert backfill failed")
        start_digest_scheduler()
        from ..consult import start_digest_scheduler as _start_consult_digest

        _start_consult_digest()  # v0.17: does nothing until the hospital switches the digest on
        from ..fallback import start_sweeper

        start_sweeper()
        from ..reports import start_scheduler as _start_reports

        _start_reports()
        from .. import health as _health

        _health.IN_SERVER = True
        _health.start_health_checker()
        if get_settings().selftest_on_startup:
            from ..selftest import run_if_new_version

            run_if_new_version()
        yield
        for srv in servers:
            srv.shutdown()

    app = FastAPI(title=get_settings().brand_name or BRAND_NAME, version=__version__, docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.add_middleware(SessionMiddleware, secret_key=s.secret_key, max_age=s.session_max_age_s,
                       same_site="lax", https_only=s.base_url.startswith("https"))
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        h = resp.headers
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "no-referrer")
        h.setdefault("Cache-Control", "no-store")  # pages contain PHI: never cache in browsers/proxies
        if not request.url.path.startswith("/api/docs"):
            h.setdefault("Content-Security-Policy",
                         "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                         "img-src 'self' data:; frame-ancestors 'none'; form-action 'self'")
        if s.base_url.startswith("https"):
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    app.include_router(api_router)

    @app.exception_handler(LoginRequired)
    async def _login_redirect(request: Request, exc: LoginRequired):
        return RedirectResponse(f"/login?next={request.url.path}", status_code=303)

    # ------------------------------------------------------------------ auth
    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request, next: str = "/", error: str | None = None):
        return render(request, "login.html", None, next=next, error=error)

    @app.post("/login")
    def login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/"),
              db: Session = Depends(get_db)):
        u, err = login_user(db, username.strip(), password)
        if not u:
            audit(db, username[:64], "login_failed", detail=err)
            return render(request, "login.html", None, next=next, error=err)
        from .. import consult as _consult

        problem = _consult.access_problem(u, _consult.client_ip(request))
        if problem:  # v0.17: account end date passed, or a consultant not on the hospital VPN
            audit(db, u, "login_refused", detail=problem)
            return render(request, "login.html", None, next=next, error=problem)
        request.session.clear()
        request.session["user_id"] = u.id
        request.session["seen"] = int(time.time())
        audit(db, u, "login", detail=f"{u.auth_source} from {_consult.client_ip(request)}")
        if u.role == _consult.CONSULTANT and next in ("", "/"):
            next = "/consult"  # the consultant's home: every hospital on one page
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        return RedirectResponse(safe_next, status_code=303)

    @app.get("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    # ------------------------------------------------------------------ dashboard
    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, d: int | None = None, days: int | None = None, edit: int = 0, msg: str = "",
                  user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import dashboards as dash

        mine = dash.user_dashboards(db, user)
        cur = None
        if d is not None:
            cur = db.get(Dashboard, d)
            if cur is None or not dash.can_view(cur, user):
                raise HTTPException(404)
        cur = cur or mine[0]
        days = max(1, min(int(days), 3650)) if days else None
        ctx = dash.Ctx(db, user, cur.filters or {}, days)
        widgets = [dict(w, result=dash.compute(ctx, w), meta=dash.WIDGETS[w["type"]])
                   for w in dash.clean_layout(cur.widgets)]
        return render(request, "dashboard.html", user, mine=mine, cur=cur, widgets=widgets,
                      editable=cur.user_id == user.id, edit=bool(edit) and cur.user_id == user.id,
                      days=days or (cur.filters or {}).get("days", 30), day_choices=dash.DAY_CHOICES,
                      opts=dash.options(db), presets=dash.preset_choices(), shared=dash.shared_dashboards(db, user),
                      role_defaults={r: dash.role_default(db, r) for r in ROLES}, roles=ROLES, msg=msg,
                      layout={"name": cur.name, "filters": dash.clean_filters(cur.filters),
                              "widgets": dash.clean_layout(cur.widgets)})

    def _own_dashboard(db: Session, did: int, user: User) -> Dashboard:
        d = db.get(Dashboard, did)
        if d is None or d.user_id != user.id:
            raise HTTPException(404)
        return d

    @app.post("/dashboards/new", dependencies=[Depends(check_csrf)])
    def dashboard_new(source: str = Form("preset:blank"), name: str = Form(""), user: User = Depends(require("viewer")),
                      db: Session = Depends(get_db)):
        from .. import dashboards as dash

        if db.scalar(select(func.count()).select_from(Dashboard).where(Dashboard.user_id == user.id)) >= \
                dash.MAX_DASHBOARDS:
            raise HTTPException(400, f"At most {dash.MAX_DASHBOARDS} dashboards per user")
        try:
            d = dash.create(db, user, source, name)
        except PermissionError:
            raise HTTPException(404)
        audit(db, user, "dashboard_new", str(d.id), source)
        return RedirectResponse(f"/?d={d.id}&edit={1 if source == 'preset:blank' else 0}", status_code=303)

    @app.post("/dashboards/import", dependencies=[Depends(check_csrf)])
    async def dashboard_import(request: Request, user: User = Depends(require("viewer")), db: Session = Depends(get_db)):
        from .. import dashboards as dash

        form = await request.form()
        raw = form.get("file")
        text_ = (await raw.read()).decode("utf-8", "replace") if hasattr(raw, "read") else str(form.get("json") or "")
        try:
            data = json.loads(text_[:500_000])
            assert isinstance(data, dict) and isinstance(data.get("widgets"), list)
        except Exception:
            raise HTTPException(400, "Not a DoseTrack dashboard file")
        pos = (db.scalar(select(func.max(Dashboard.position)).where(Dashboard.user_id == user.id)) or 0) + 1
        # scanner and protocol ids differ between hospitals: keep them only if they exist here
        dev_ids = set(db.scalars(select(Device.id)))
        sp_ids = set(db.scalars(select(StandardProtocol.id)))
        widgets = dash.clean_layout(data["widgets"])
        for w in widgets:
            if "devices" in w["p"]:
                w["p"]["devices"] = [i for i in w["p"]["devices"] if i in dev_ids] or None
                if not w["p"]["devices"]:
                    del w["p"]["devices"]
            if w["p"].get("protocol") and w["p"]["protocol"] not in sp_ids:
                del w["p"]["protocol"]
        f = dash.clean_filters(data.get("filters"))
        f["devices"] = [i for i in f.get("devices", []) if i in dev_ids]
        if not f["devices"]:
            f.pop("devices")
        d = Dashboard(user_id=user.id, name=str(data.get("name") or "Imported")[:60], position=pos, widgets=widgets,
                      filters=f)
        db.add(d)
        db.flush()
        audit(db, user, "dashboard_import", str(d.id))
        return RedirectResponse(f"/?d={d.id}&msg=Dashboard+imported", status_code=303)

    @app.post("/dashboards/preview", dependencies=[Depends(check_csrf)])
    def dashboard_preview(d: int = Form(...), spec: str = Form(...), user: User = Depends(require("viewer")),
                          db: Session = Depends(get_db)):
        """Live preview for the chart builder: the same computation the saved widget will use."""
        from .. import dashboards as dash
        from ..chartbuilder import compute

        cur = db.get(Dashboard, d)
        if cur is None or not dash.can_view(cur, user):
            raise HTTPException(404)
        try:
            sp = json.loads(spec[:50_000])
        except ValueError:
            raise HTTPException(400, "Spec is not valid JSON")
        f = dash.clean_filters(cur.filters)
        return compute(db, sp, f.get("days", 30), f.get("devices", []))

    @app.get("/dashboards/drill", response_class=HTMLResponse)
    def dashboard_drill(request: Request, d: int = 0, spec: str = "", x: str | None = None, g: str | None = None,
                        lo: float | None = None, hi: float | None = None, hi_incl: int = 0, field: str = "",
                        date_from: str = "", date_to: str = "", modality: str = "", devices: str = "",
                        protocol: str = "", days: int = 0, title: str = "", what: str = "",
                        user: User = Depends(ui_user), db: Session = Depends(get_db)):
        """Click-through from any dashboard chart: the studies behind the clicked point, bar, bin or box."""
        from .. import dashboards as dash
        from ..chartbuilder import DRILL_LIMIT, drill

        ctx_days, ctx_devs = 30, []
        if d:
            cur = db.get(Dashboard, d)
            if cur is None or not dash.can_view(cur, user):
                raise HTTPException(404)
            f = dash.clean_filters(cur.filters)
            ctx_days, ctx_devs = f.get("days", 30), f.get("devices", [])
        if spec:
            try:
                sp = json.loads(spec[:20_000])
            except ValueError:
                raise HTTPException(400, "Spec is not valid JSON")
        else:  # built-in widget: simple filters
            sp = {"level": "study", "chart": "table",
                  "filters": {"modality": modality, "protocol": protocol, "days": days or None,
                              "devices": [v for v in devices.split(",") if v.strip().isdigit()]}}
        df, dt_ = _parse_date(date_from), _parse_date(date_to)
        to_dt = lambda v: datetime.combine(v, datetime.min.time()) if v else None  # noqa: E731
        rows, total = drill(db, sp, ctx_days, ctx_devs, x=x, g=g, lo=lo, hi=hi, field=field or None,
                            date_from=to_dt(df), date_to=to_dt(dt_), hi_incl=bool(hi_incl))
        audit(db, user, "chart_drill", "studies", f"{title[:60]} | {what[:80]} | n={total}")
        return render(request, "drill.html", user, rows=rows, total=total, limit=DRILL_LIMIT, title=title[:120],
                      what=what[:200], back=_local_back(request))

    @app.get("/dashboards/{did}/export")
    def dashboard_export(did: int, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import dashboards as dash

        d = db.get(Dashboard, did)
        if d is None or not dash.can_view(d, user):
            raise HTTPException(404)
        body = json.dumps({"dosetrack_dashboard": 1, "name": d.name, "filters": dash.clean_filters(d.filters),
                           "widgets": dash.clean_layout(d.widgets)}, indent=1)
        fn = re.sub(r"[^A-Za-z0-9_-]+", "-", d.name).strip("-") or "dashboard"
        return Response(body, media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="dosetrack-dashboard-{fn}.json"'})

    @app.post("/dashboards/{did}/save", dependencies=[Depends(check_csrf)])
    def dashboard_save(did: int, layout: str = Form(...), user: User = Depends(require("viewer")),
                       db: Session = Depends(get_db)):
        from .. import dashboards as dash

        d = _own_dashboard(db, did, user)
        try:
            data = json.loads(layout[:500_000])
        except ValueError:
            raise HTTPException(400, "Layout is not valid JSON")
        d.widgets = dash.clean_layout(data.get("widgets"))
        d.filters = dash.clean_filters(data.get("filters"))
        if str(data.get("name") or "").strip():
            d.name = str(data["name"]).strip()[:60]
        audit(db, user, "dashboard_save", str(d.id), f"{len(d.widgets)} widgets")
        return RedirectResponse(f"/?d={d.id}&msg=Dashboard+saved", status_code=303)

    @app.post("/dashboards/{did}/action", dependencies=[Depends(check_csrf)])
    def dashboard_action(did: int, action: str = Form(...), role: str = Form(""), name: str = Form(""),
                         user: User = Depends(require("viewer")), db: Session = Depends(get_db)):
        from .. import dashboards as dash

        d = _own_dashboard(db, did, user)
        dest, msg = f"/?d={d.id}", ""
        if action == "rename" and name.strip():
            d.name = name.strip()[:60]
        elif action in ("share", "unshare"):
            d.shared = action == "share"
            msg = "Shared with everyone" if d.shared else "No longer shared"
        elif action in ("left", "right"):
            mine = dash.user_dashboards(db, user)
            i = next(k for k, x in enumerate(mine) if x.id == d.id)
            j = i - 1 if action == "left" else i + 1
            if 0 <= j < len(mine):
                mine[i], mine[j] = mine[j], mine[i]
            for k, x in enumerate(mine):
                x.position = k
        elif action == "reset":
            src = dash.role_default(db, user.role)
            p = dash.preset(dash.PRESET_FOR_ROLE.get(user.role, "lead"), db)
            d.widgets = dash.clean_layout(src.widgets) if src else p["widgets"]
            d.filters = dash.clean_filters(src.filters) if src else p["filters"]
            msg = "Reset to the default for your role"
        elif action == "make_default":
            if not has_role(user, "physicist"):
                raise HTTPException(403, "Only physicists and admins set role defaults")
            if role not in ROLES:
                raise HTTPException(400)
            for old in db.scalars(select(Dashboard).where(Dashboard.role_default == role)):
                db.delete(old)
            db.add(Dashboard(user_id=None, name=d.name, widgets=dash.clean_layout(d.widgets),
                             filters=dash.clean_filters(d.filters), role_default=role))
            msg = f"Now the starting dashboard for new {role} users"
        elif action == "clear_default":
            if not has_role(user, "physicist") or role not in ROLES:
                raise HTTPException(403)
            for old in db.scalars(select(Dashboard).where(Dashboard.role_default == role)):
                db.delete(old)
            msg = f"{role} users start from the built-in preset again"
        elif action == "delete":
            db.delete(d)
            db.flush()
            dest, msg = "/", "Dashboard deleted"
        else:
            raise HTTPException(400)
        audit(db, user, f"dashboard_{action}", str(did), role or name or None)
        sep = "&" if "?" in dest else "?"
        return RedirectResponse(dest + (f"{sep}msg={quote_plus(msg)}" if msg else ""), status_code=303)

    # ------------------------------------------------------------------ technologist
    @app.get("/tech", response_class=HTMLResponse)
    def tech_home(request: Request, hours: int = 24, msg: str = "", user: User = Depends(ui_user),
                  db: Session = Depends(get_db)):
        from .. import tech

        hours = min(max(hours, 1), 24 * 14)
        mine = [int(i) for i in (user.home_device_ids or [])]
        devices = db.scalars(select(Device).where(Device.category.in_(("CT", "XA"))).order_by(
            Device.category, Device.id)).all()
        rows = tech.recent_studies(db, mine or None, hours)
        waiting = tech.awaiting_reason(db, mine or None)
        return render(request, "tech_home.html", user, rows=rows, waiting=waiting, devices=devices, mine=mine,
                      hours=hours, reasons=tech.REASONS, msg=msg)

    @app.post("/tech/devices", dependencies=[Depends(check_csrf)])
    async def tech_devices(request: Request, user: User = Depends(require("viewer")), db: Session = Depends(get_db)):
        form = await request.form()
        ids = sorted({int(v) for v in form.getlist("device") if str(v).isdigit()})
        u = db.get(User, user.id)
        u.home_device_ids = ids or None
        audit(db, user, "home_devices", None, ",".join(map(str, ids)) or "all")
        return RedirectResponse("/tech?msg=Scanners+saved", status_code=303)

    @app.get("/tech/prior", response_class=HTMLResponse)
    def tech_prior(request: Request, q: str = "", pid: int | None = None, user: User = Depends(ui_user),
                   db: Session = Depends(get_db)):
        from .. import tech

        matches, patient, info = [], None, None
        if pid:
            patient = db.get(Patient, pid)
            if not patient:
                raise HTTPException(404)
            info = tech.prior_dose(db, patient)
            audit(db, user, "prior_dose_check", str(pid))
        elif q.strip():
            term = f"%{q.strip()}%"
            matches = db.scalars(select(Patient).where(
                (Patient.patient_id.ilike(term)) | (Patient.name.ilike(term))).limit(25)).all()
            if len(matches) == 1:
                return RedirectResponse(f"/tech/prior?pid={matches[0].id}", status_code=303)
        return render(request, "tech_prior.html", user, q=q, matches=matches, patient=patient, info=info)

    @app.post("/alerts/{aid}/reason", dependencies=[Depends(check_csrf)])
    def alert_reason(aid: int, reason_code: str = Form(...), reason_text: str = Form(""), next: str = Form(""),
                     user: User = Depends(require("technologist")), db: Session = Depends(get_db)):
        from .. import tech

        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        dest = next if next.startswith("/") and not next.startswith("//") else f"/alerts/{aid}"
        try:
            tech.set_group_reason(db, a, reason_code, reason_text, user.username)
        except ValueError as e:
            sep = "&" if "?" in dest else "?"
            return RedirectResponse(f"{dest}{sep}msg={quote_plus(str(e))}", status_code=303)
        audit(db, user, "alert_reason", str(aid), reason_code)
        return RedirectResponse(dest, status_code=303)

    # ------------------------------------------------------------------ studies
    @app.get("/studies")
    def studies(request: Request, modality: str = "", device: str = "", date_from: str = "", date_to: str = "",
                q: str = "", alerted: str = "", protocol: str = "", page: int = 1, format: str = "html",
                user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stmt = study_query(db, modality=modality or None, device_id=device or None,
                           date_from=_parse_date(date_from), date_to=_parse_date(date_to), q=q.strip() or None,
                           alerted=bool(alerted), standard_protocol_id=protocol or None)
        _site_ids = _site_devices(request, db)
        if _site_ids is not None and not device:
            stmt = stmt.where(Study.device_id.in_(_site_ids or [-1]))
        if format == "csv":
            audit(db, user, "export_csv", "studies", str(request.query_params))
            return _csv_response(db.scalars(stmt).unique().all())
        per = 50
        total = db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
        rows = db.scalars(stmt.offset((page - 1) * per).limit(per)).unique().all()
        devices = db.scalars(select(Device).order_by(Device.category, Device.station_name)).all()
        stds = db.scalars(select(StandardProtocol).order_by(StandardProtocol.modality, StandardProtocol.name)).all()
        return render(request, "studies.html", user, rows=rows, total=total, page=page, per=per, devices=devices,
                      stds=stds, f=dict(modality=modality, device=device, date_from=date_from, date_to=date_to, q=q,
                                        alerted=alerted, protocol=protocol), qs=str(request.query_params))

    def _csv_response(rows: list[Study]):
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["study_datetime", "patient_id", "patient_name", "age", "sex", "accession", "modality", "device",
                    "standard_protocol", "description", "kar_gy", "kap_gycm2", "fluoro_time_min", "dlp_mgycm", "ctdivol_max_mgy",
                    "ctdivol_sum_mgy", "effective_dose_msv_est", "events", "study_uid"])
        for s in rows:
            w.writerow([s.study_datetime.isoformat(), s.patient.patient_id, s.patient.name, s.patient_age_years,
                        s.patient.sex, s.accession_number, s.modality, s.device.label,
                        s.standard_protocol.name if s.standard_protocol else "", s.study_description,
                        s.rp_dose_total_gy, s.dap_total_gycm2, _min(s.fluoro_time_s), s.dlp_total_mgycm,
                        s.ctdivol_max_mgy, s.ctdivol_sum_mgy, s.effective_dose_msv, s.event_count,
                        s.study_instance_uid])
        buf.seek(0)
        return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                                 headers={"Content-Disposition": "attachment; filename=dosetrack_studies.csv"})

    @app.get("/studies/{study_id}", response_class=HTMLResponse)
    def study_detail(request: Request, study_id: int, skin_error: str = "", size_error: str = "",
                     user: User = Depends(ui_user),
                     db: Session = Depends(get_db)):
        st = db.get(Study, study_id)
        if not st:
            raise HTTPException(404)
        audit(db, user, "view_study", str(study_id))
        events = st.events
        chart = None
        if st.modality == "CT":
            chart = {"labels": [e.protocol or f"#{i + 1}" for i, e in enumerate(events)],
                     "ctdi": [e.ctdivol_mgy for e in events], "dlp": [e.dlp_mgycm for e in events]}
        else:
            cum, run = [], 0.0
            for e in events:
                run += e.rp_dose_gy or 0
                cum.append(round(run, 5))
            chart = {"labels": [(e.datetime_started.strftime("%H:%M:%S") if e.datetime_started else f"#{i + 1}")
                                for i, e in enumerate(events)],
                     "cum": cum, "kar": [e.rp_dose_gy for e in events],
                     "fluoro": [bool(e.event_type and e.event_type.lower().startswith("fluoro")) for e in events]}
        sources = db.scalars(select(ReceivedObject).where(ReceivedObject.study_id == st.id)
                             .order_by(ReceivedObject.received_at)).all()
        skin_map = db.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == st.id))
        skin_json = None
        if skin_map is not None:
            skin_json = {"grid": skin_map.grid, "dz": skin_map.dz_cm, "dtheta": skin_map.dtheta_deg,
                         "ztop": skin_map.z_top_cm, "a": (skin_map.phantom or {}).get("a_cm", 17),
                         "b": (skin_map.phantom or {}).get("b_cm", 11)}
        skin_history = db.scalars(select(AuditLog).where(AuditLog.target == str(st.id),
                                                         AuditLog.action.in_(("skindose_adjust", "skindose_reset",
                                                                              "ct_size_adjust", "ct_size_reset")))
                                  .order_by(AuditLog.id.desc()).limit(10)).all()
        documents = db.scalars(select(GeneratedDocument).where(GeneratedDocument.study_id == st.id)
                               .order_by(GeneratedDocument.created_at.desc())).all()
        from .. import ecqm, imagequality

        cms_cat = None
        if st.modality == "CT":
            ecqm.update_study(st, db)
            cms_cat = ecqm.CATEGORIES.get(st.cms_category or "")
        scan_json = _scan_json(st) if st.modality == "CT" else None
        return render(request, "study.html", user, s=st, cms_cat=cms_cat, cms_choices=ecqm.category_choices(),
                      scan_json=scan_json,
                      noise=imagequality.noise_status(st) if st.modality == "CT" else None,
                      noise_rows=sorted((st.noise_series or {}).items(), key=lambda kv: kv[1].get("noise_3mm", 999)), events=events, chart=chart, sources=sources,
                      skin_map=skin_map, skin_json=skin_json, documents=documents, skin_error=skin_error,
                      skin_fields=_skin_fields(), skin_history=skin_history, size_error=size_error,
                      size_fields=__import__("dosetrack.ssde", fromlist=["SIZE_FIELDS"]).SIZE_FIELDS,
                      organs=sorted_organs((st.organ_doses or {}).get("organs_mgy", {})),
                      organ_labels=_organ_labels(), default_organ_method=_default_organ_method(db))

    @app.get("/studies/{study_id}/localizer/{view}")
    def localizer_picture(study_id: int, view: str, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from ..models import LocalizerImage

        pic = db.scalar(select(LocalizerImage).where(LocalizerImage.study_id == study_id, LocalizerImage.view == view))
        if pic is None:
            raise HTTPException(404, "No localizer picture kept for this exam")
        return Response(pic.png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/studies/{study_id}/scan-range", dependencies=[Depends(check_csrf)])
    async def scan_range_save(request: Request, study_id: int, user: User = Depends(require("physicist")),
                              db: Session = Depends(get_db)):
        from .. import anatomy, organdose
        from ..alerts import evaluate_study

        st = db.get(Study, study_id)
        if not st or st.modality != "CT":
            raise HTTPException(404)
        form = await request.form()
        e_before = st.effective_dose_icrp103_msv
        if form.get("action") == "restore":
            anatomy.restore_auto_ranges(st, user.username)
            action = "scan_range_restore"
        else:
            ranges = {}
            for ev in st.events:
                a, b = form.get(f"start_{ev.id}"), form.get(f"end_{ev.id}")
                if a in (None, "") or b in (None, ""):
                    continue
                try:
                    fa, fb = float(a), float(b)
                except ValueError:
                    raise HTTPException(400, "Scan range must be numbers (cm below the top of the head)")
                if not (0 <= fa <= 230 and 0 <= fb <= 230) or abs(fb - fa) < 0.5:
                    raise HTTPException(400, "Scan range must lie between 0 and 230 cm and be at least 0.5 cm long")
                ranges[ev.id] = (fa, fb)
            anatomy.set_manual_ranges(st, ranges, user.username, str(form.get("reason", "")).strip()[:500] or None)
            action = "scan_range_adjust"
        organdose.update_study(st)
        anat = dict(st.anatomy or {})
        if anat.get("log"):
            log = list(anat["log"])
            log[-1] = dict(log[-1], e_before=e_before, e_after=st.effective_dose_icrp103_msv)
            anat["log"] = log
            st.anatomy = anat
        evaluate_study(db, st)
        audit(db, user, action, str(study_id), f"E {e_before} -> {st.effective_dose_icrp103_msv} mSv")
        return RedirectResponse(f"/studies/{study_id}#scan-range", status_code=303)

    @app.post("/studies/{study_id}/skindose", dependencies=[Depends(check_csrf)])
    async def skindose_adjust(request: Request, study_id: int, user: User = Depends(require("physicist")),
                              db: Session = Depends(get_db)):
        import json

        from .. import skindose
        from ..alerts import evaluate_study

        st = db.get(Study, study_id)
        if not st or st.modality != "XA":
            raise HTTPException(404)
        form = await request.form()
        before = db.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == st.id))
        old_psd, old_adj = (before.psd_gy, before.overrides) if before else (None, None)
        if form.get("action") == "reset":
            adj, reason = {}, None
        else:
            try:
                adj = skindose.clean_overrides({k: form.get(k) for k in skindose.ADJUSTABLE})
            except ValueError as e:
                return RedirectResponse(f"/studies/{study_id}?skin_error={str(e)[:200]}#skin-adjust", status_code=303)
            reason = str(form.get("reason", "")).strip()[:1000] or None
        m = skindose.update_study(db, st, overrides=adj, user=user.username, reason=reason)
        db.flush()
        new_alerts = evaluate_study(db, st, scopes=("study", "cumulative"))
        audit(db, user, "skindose_reset" if not adj else "skindose_adjust", str(study_id),
              json.dumps({"before": {"psd_gy": old_psd, "overrides": old_adj},
                          "after": {"psd_gy": m.psd_gy, "overrides": adj}, "reason": reason,
                          "new_alerts": len(new_alerts)})[:4000])
        return RedirectResponse(f"/studies/{study_id}#skinmap", status_code=303)

    @app.post("/studies/{study_id}/size", dependencies=[Depends(check_csrf)])
    async def ct_size_adjust(request: Request, study_id: int, user: User = Depends(require("physicist")),
                             db: Session = Depends(get_db)):
        import json

        from .. import organdose, ssde
        from ..alerts import evaluate_study
        from ..ingest import _recompute

        st = db.get(Study, study_id)
        if not st or st.modality != "CT":
            raise HTTPException(404)
        form = await request.form()
        before = {"wed_cm": st.wed_cm, "ssde_max_mgy": st.ssde_max_mgy,
                  "effective_dose_icrp103_msv": st.effective_dose_icrp103_msv, "overrides": st.size_overrides}
        if form.get("action") == "reset":
            if st.size_overrides:
                ssde.restore_size(st)
            st.size_overrides = st.size_adjusted_by = st.size_adjusted_at = st.size_adjust_reason = None
            reason = None
        else:
            try:
                ov = ssde.clean_size_overrides({k: form.get(k) for k in ssde.SIZE_FIELDS})
            except ValueError as e:
                return RedirectResponse(f"/studies/{study_id}?size_error={str(e)[:200]}#size-adjust",
                                        status_code=303)
            if not ov:
                return RedirectResponse(f"/studies/{study_id}?size_error=Enter+at+least+one+value#size-adjust",
                                        status_code=303)
            if st.size_overrides:
                ssde.restore_size(st)  # always start again from the automatic values
            else:
                st.size_original = ssde.snapshot_size(st)
            ssde.apply_size_overrides(st, ov)
            reason = str(form.get("reason", "")).strip()[:1000] or None
            st.size_overrides, st.size_adjusted_by = ov, user.username
            st.size_adjusted_at, st.size_adjust_reason = datetime.now().replace(microsecond=0), reason
        _recompute(st)
        organdose.update_study(st)
        from .. import ecqm

        ecqm.update_study(st, db)
        db.flush()
        new_alerts = evaluate_study(db, st)
        audit(db, user, "ct_size_reset" if form.get("action") == "reset" else "ct_size_adjust", str(study_id),
              json.dumps({"before": before, "after": {"wed_cm": st.wed_cm, "ssde_max_mgy": st.ssde_max_mgy,
                                                       "effective_dose_icrp103_msv": st.effective_dose_icrp103_msv,
                                                       "overrides": st.size_overrides},
                          "reason": reason, "new_alerts": len(new_alerts)}, default=str)[:4000])
        return RedirectResponse(f"/studies/{study_id}#organ-dose", status_code=303)

    @app.post("/studies/{study_id}/cms-category", dependencies=[Depends(check_csrf)])
    async def cms_category_set(request: Request, study_id: int, user: User = Depends(require("physicist")),
                               db: Session = Depends(get_db)):
        from .. import ecqm

        st = db.get(Study, study_id)
        if not st or st.modality != "CT":
            raise HTTPException(404)
        form = await request.form()
        code = str(form.get("cms_category", ""))
        before = (st.cms_category, st.cms_category_source)
        if code == "" or code not in ecqm.CATEGORIES:
            st.cms_category_source = None  # back to the standard protocol's category
        else:
            st.cms_category, st.cms_category_source = code, "manual"
        ecqm.update_study(st, db)
        audit(db, user, "cms_category_set", str(study_id),
              f"{before[0]} ({before[1]}) -> {st.cms_category} ({st.cms_category_source})")
        return RedirectResponse(f"/studies/{study_id}#image-quality", status_code=303)

    def _skin_fields():
        from ..skindose import ADJUSTABLE, ORIENTATIONS

        return {"labels": ADJUSTABLE, "orientations": ORIENTATIONS}

    # ------------------------------------------------------------------ patients
    @app.get("/patients", response_class=HTMLResponse)
    def patients(request: Request, q: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stmt = select(Patient, func.count(Study.id), func.max(Study.study_datetime)).join(Study).group_by(Patient.id)
        if q.strip():
            like = f"%{q.strip()}%"
            stmt = stmt.where((Patient.patient_id.ilike(like)) | (Patient.name.ilike(like)))
        rows = db.execute(stmt.order_by(func.max(Study.study_datetime).desc()).limit(200)).all()
        return render(request, "patients.html", user, rows=rows, q=q)

    @app.get("/patients/{pid}", response_class=HTMLResponse)
    def patient_detail(request: Request, pid: int, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        p = db.get(Patient, pid)
        if not p:
            raise HTTPException(404)
        audit(db, user, "view_patient", p.patient_id)
        hist = patient_history(db, p)
        alerts = db.scalars(select(Alert).where(Alert.patient_id == p.id).order_by(Alert.created_at.desc())).all()
        return render(request, "patient.html", user, p=p, hist=hist, alerts=alerts,
                      studies=sorted(p.studies, key=lambda s: s.study_datetime, reverse=True))

    # ------------------------------------------------------------------ alerts
    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(request: Request, status: str = "open", severity: str = "", followup: str = "", reason: str = "",
               msg: str = "", grouped: str = "1", snoozed: str = "", for_role: str | None = None, rule: str = "",
               date_from: str = "", date_to: str = "", outcome: str = "",
               user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import hygiene, tech

        now = datetime.now()
        if for_role is None:  # technologists see what is routed to them; physicists see everything by default
            for_role = "technologist" if user.role == "technologist" else ""
        stmt = select(Alert).join(Study)
        if grouped and not rule:
            stmt = stmt.where(Alert.group_id.is_(None))
        if snoozed == "only":
            stmt = stmt.where(Alert.snoozed_until > now)
        elif snoozed != "all":
            stmt = stmt.where(or_(Alert.snoozed_until.is_(None), Alert.snoozed_until <= now))
        if for_role in hygiene.ROLES_ROUTABLE:
            stmt = stmt.where(or_(Alert.routed_to.contains(for_role), Alert.routed_to.is_(None)))
        if rule.isdigit():
            stmt = stmt.where(Alert.rule_id == int(rule))
        if _parse_date(date_from):
            stmt = stmt.where(Study.study_datetime >= _parse_date(date_from))
        if _parse_date(date_to):
            stmt = stmt.where(Study.study_datetime < _parse_date(date_to) + timedelta(days=1))
        if outcome in hygiene.OUTCOMES:
            stmt = stmt.where(Alert.outcome == outcome)
        if reason == "none":
            stmt = stmt.where(Alert.reason_code.is_(None))
        elif reason == "given":
            stmt = stmt.where(Alert.reason_code.is_not(None))
        elif reason == "action":
            stmt = stmt.where(Alert.reason_code.in_(tuple(tech.NEEDS_PHYSICIST)))
        if status:
            stmt = stmt.where(Alert.status == status)
        if severity:
            stmt = stmt.where(Alert.severity == severity)
        if followup:
            stmt = stmt.where(Alert.requires_followup.is_(True), Alert.followup_completed.is_(False))
        _site_ids = _site_devices(request, db)
        if _site_ids is not None:
            stmt = stmt.where(Study.device_id.in_(_site_ids or [-1]))
        rows = db.scalars(stmt.order_by(Alert.created_at.desc()).limit(500)).all()
        groups = hygiene.group_counts(db, [a.id for a in rows if a.group_id is None])
        explained = db.scalar(select(func.count()).select_from(Alert).where(
            Alert.status == "open", Alert.severity != "critical", Alert.reason_code.is_not(None),
            Alert.reason_code.not_in(tuple(tech.NEEDS_PHYSICIST)), Alert.requires_followup.is_(False))) or 0
        return render(request, "alerts.html", user, rows=rows, reasons=tech.REASONS, explained=explained, msg=msg,
                      groups=groups, roles=hygiene.ROLES_ROUTABLE, outcomes=hygiene.OUTCOMES,
                      rule_name=(db.get(AlertRule, int(rule)).name if rule.isdigit() and db.get(AlertRule, int(rule)) else ""),
                      f=dict(status=status, severity=severity, followup=followup, reason=reason, grouped=grouped,
                             snoozed=snoozed, for_role=for_role, rule=rule, date_from=date_from, date_to=date_to,
                             outcome=outcome))

    @app.post("/alerts-ack-explained", dependencies=[Depends(check_csrf)])
    def alerts_ack_explained(user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        """Acknowledge open notice/warning alerts that a technologist has explained with a routine reason.
        Critical alerts, alerts needing patient follow-up and reasons that ask for a physicist are left open."""
        from .. import tech

        now = datetime.now().replace(microsecond=0)
        rows = db.scalars(select(Alert).where(
            Alert.status == "open", Alert.severity != "critical", Alert.reason_code.is_not(None),
            Alert.reason_code.not_in(tuple(tech.NEEDS_PHYSICIST)), Alert.requires_followup.is_(False))).all()
        for a in rows:
            a.status, a.acknowledged_by, a.acknowledged_at = "acknowledged", user.username, now
            a.outcome = a.outcome or "appropriate"
            stamp = f"[{now:%Y-%m-%d %H:%M} {user.username}] Acknowledged with technologist reason: " \
                    f"{tech.REASONS.get(a.reason_code, a.reason_code)}"
            a.notes = f"{a.notes}\n{stamp}" if a.notes else stamp
        audit(db, user, "alerts_ack_explained", None, str(len(rows)))
        return RedirectResponse(f"/alerts?msg=Acknowledged+{len(rows)}+explained+alerts", status_code=303)

    @app.get("/alerts/fatigue", response_class=HTMLResponse)
    def alert_fatigue(request: Request, days: int = 90, msg: str = "", user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        """Alert load (v0.13): alerts per 100 exams by rule, scanner and role; outcomes; threshold suggestions."""
        from .. import hygiene
        from ..models import AlertSnooze

        days = max(7, min(730, days))
        st = hygiene.fatigue_stats(db, days, get_settings().alert_target_per_100)
        snoozes = db.scalars(select(AlertSnooze).where(AlertSnooze.active.is_(True), AlertSnooze.until > datetime.now())
                             .order_by(AlertSnooze.until)).all()
        devices = {d.id: d.label for d in db.scalars(select(Device))}
        stds = {p.id: p.name for p in db.scalars(select(StandardProtocol))}
        return render(request, "alert_fatigue.html", user, st=st, days=days, snoozes=snoozes, devices=devices,
                      stds=stds, outcomes=hygiene.OUTCOMES, delivery=hygiene.DELIVERY, msg=msg)

    @app.post("/alerts/{aid}/snooze", dependencies=[Depends(check_csrf)])
    def alert_snooze(aid: int, days: int = Form(7), reason: str = Form(...), scope: str = Form("alert"),
                     user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        """Snooze one alert, or this alert's rule (optionally on this scanner or protocol) for a while."""
        from .. import hygiene
        from ..models import AlertSnooze

        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        if not reason.strip():
            return RedirectResponse(f"/alerts/{aid}?msg=Give+a+reason+for+the+snooze", status_code=303)
        days = max(1, min(365, days))
        if scope == "alert":
            hygiene.snooze_alert(a, days, reason, user.username)
            for m in (hygiene.group_members(db, a) if a.group_id is None else []):
                hygiene.snooze_alert(m, days, reason, user.username)
        elif a.rule_id:
            if a.severity == "critical":
                return RedirectResponse(f"/alerts/{aid}?msg=Critical+rules+cannot+be+snoozed", status_code=303)
            sz = AlertSnooze(rule_id=a.rule_id, until=datetime.now().replace(microsecond=0) + timedelta(days=days),
                             reason=reason.strip()[:500], created_by=user.username,
                             device_id=a.study.device_id if scope == "rule_device" else None,
                             standard_protocol_id=(a.study.standard_protocol.id if scope == "rule_protocol" and
                                                   a.study.standard_protocol else None))
            db.add(sz)
            hygiene.snooze_alert(a, days, "Rule snoozed: " + reason, user.username)
        audit(db, user, "alert_snooze", str(aid), f"{scope} {days}d: {reason[:200]}")
        return RedirectResponse(f"/alerts/{aid}?msg=Snoozed+for+{days}+days", status_code=303)

    @app.post("/alerts/{aid}/unsnooze", dependencies=[Depends(check_csrf)])
    def alert_unsnooze(aid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        a.snoozed_until = None
        audit(db, user, "alert_unsnooze", str(aid))
        return RedirectResponse(f"/alerts/{aid}", status_code=303)

    @app.post("/snoozes/{sid}/end", dependencies=[Depends(check_csrf)])
    def snooze_end(sid: int, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..models import AlertSnooze

        sz = db.get(AlertSnooze, sid)
        if sz:
            sz.active = False
            audit(db, user, "snooze_end", str(sid))
        return RedirectResponse("/alerts/fatigue?msg=Snooze+ended", status_code=303)

    @app.post("/alerts-digest-now", dependencies=[Depends(check_csrf)])
    def alerts_digest_now(user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..hygiene import send_digest

        r = send_digest(db)
        audit(db, user, "alert_digest_manual", None, str(r))
        n = sum(r.values())
        return RedirectResponse(f"/alerts/fatigue?msg=Digest+sent+({n}+alerts)" if n else
                                "/alerts/fatigue?msg=Nothing+new+for+the+digest+(or+no+e-mail+configured)", status_code=303)

    @app.get("/alerts/{aid}", response_class=HTMLResponse)
    def alert_detail(request: Request, aid: int, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        from .. import hygiene, tech

        leader = db.get(Alert, a.group_id) if a.group_id else None
        members = hygiene.group_members(db, a) if a.group_id is None else []
        return render(request, "alert.html", user, a=a, reasons=tech.REASONS, leader=leader, members=members,
                      outcomes=hygiene.OUTCOMES, snoozed=hygiene.is_snoozed(a), msg=request.query_params.get("msg", ""))

    @app.post("/alerts/{aid}", dependencies=[Depends(check_csrf)])
    def alert_update(aid: int, action: str = Form(...), notes: str = Form(""), followup_completed: str = Form(""),
                     outcome: str = Form(""), user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        a = db.get(Alert, aid)
        if not a:
            raise HTTPException(404)
        now = datetime.now().replace(microsecond=0)
        if notes.strip():
            stamp = f"[{now:%Y-%m-%d %H:%M} {user.username}] {notes.strip()}"
            a.notes = f"{a.notes}\n{stamp}" if a.notes else stamp
        a.followup_completed = bool(followup_completed)
        from .. import hygiene

        if action in ("acknowledge", "resolve") and outcome not in hygiene.OUTCOMES and not a.outcome:
            return RedirectResponse(f"/alerts/{aid}?msg=Choose+an+outcome+before+closing+the+alert", status_code=303)
        if action == "acknowledge" and a.status == "open":
            hygiene.close(db, a, "acknowledged", user.username, outcome, notes.strip())
        elif action == "resolve":
            hygiene.close(db, a, "resolved", user.username, outcome, notes.strip())
        elif action == "reopen":
            a.status = "open"
        audit(db, user, f"alert_{action}", str(aid), notes[:500] or None)
        return RedirectResponse(f"/alerts/{aid}", status_code=303)

    # ------------------------------------------------------------------ rules
    @app.get("/rules", response_class=HTMLResponse)
    def rules(request: Request, msg: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        rows = db.scalars(select(AlertRule).order_by(AlertRule.modality.desc(), AlertRule.scope, AlertRule.id)).all()
        counts = dict(db.execute(select(Alert.rule_id, func.count()).group_by(Alert.rule_id)).all())
        return render(request, "rules.html", user, rows=rows, counts=counts, msg=msg)

    @app.get("/rules/{rid}", response_class=HTMLResponse)
    def rule_edit(request: Request, rid: str, user: User = Depends(require("physicist")),
                  db: Session = Depends(get_db)):
        r = AlertRule(enabled=True, modality="XA", scope="study", metric="rp_dose_gy", threshold=0,
                      severity="warning") if rid == "new" else db.get(AlertRule, int(rid))
        if r is None:
            raise HTTPException(404)
        devices = db.scalars(select(Device).order_by(Device.station_name)).all()
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.modality, StandardProtocol.name)).all()
        from ..hygiene import DELIVERY, ROLES_ROUTABLE

        return render(request, "rule_edit.html", user, r=r, rid=rid, metrics=metric_choices(), devices=devices,
                      severities=SEVERITIES, stds=stds, delivery_choices=DELIVERY, route_choices=ROLES_ROUTABLE)

    @app.post("/rules/{rid}", dependencies=[Depends(check_csrf)])
    async def rule_save(request: Request, rid: str, user: User = Depends(require("physicist")),
                        db: Session = Depends(get_db)):
        form = await request.form()
        if form.get("delete") and rid != "new":
            r = db.get(AlertRule, int(rid))
            if r:
                audit(db, user, "rule_delete", rid, r.name)
                db.delete(r)
            return RedirectResponse("/rules?msg=Rule+deleted", status_code=303)
        r = AlertRule() if rid == "new" else db.get(AlertRule, int(rid))
        if r is None:
            raise HTTPException(404)

        def opt_f(k):
            v = str(form.get(k, "")).strip()
            return float(v) if v else None

        metric = str(form.get("metric"))
        if metric not in METRICS:
            raise HTTPException(400, "Unknown metric")
        scope = str(form.get("scope"))
        if scope not in METRICS[metric].scopes:
            raise HTTPException(400, f"Metric {metric} does not support scope {scope}")
        r.name = str(form.get("name", "")).strip() or "Unnamed rule"
        r.description = str(form.get("description", "")).strip() or None
        r.enabled = bool(form.get("enabled"))
        r.metric, r.scope, r.modality = metric, scope, METRICS[metric].modality
        r.threshold = float(form.get("threshold") or 0)
        r.window_days = int(form.get("window_days")) if form.get("window_days") else None
        r.severity = str(form.get("severity", "warning"))
        r.phantom = str(form.get("phantom") or "") or None
        r.region = str(form.get("region") or "") or None
        r.age_min, r.age_max = opt_f("age_min"), opt_f("age_max")
        r.protocol_include = str(form.get("protocol_include") or "").strip() or None
        r.protocol_exclude = str(form.get("protocol_exclude") or "").strip() or None
        r.device_id = int(form.get("device_id")) if form.get("device_id") else None
        r.standard_protocol_id = int(form.get("standard_protocol_id")) if form.get("standard_protocol_id") else None
        r.requires_followup = bool(form.get("requires_followup"))
        r.reference = str(form.get("reference", "")).strip() or None
        r.size_adjusted = bool(form.get("size_adjusted"))
        r.reference_diameter_cm = opt_f("reference_diameter_cm")
        r.size_min_cm, r.size_max_cm = opt_f("size_min_cm"), opt_f("size_max_cm")
        r.include_monitoring = bool(form.get("include_monitoring"))
        from ..hygiene import DELIVERY, ROLES_ROUTABLE

        r.delivery = str(form.get("delivery") or "") if form.get("delivery") in DELIVERY else None
        r.route_to = ",".join(x for x in form.getlist("route_to") if x in ROLES_ROUTABLE) or None
        if rid == "new":
            db.add(r)
        db.flush()
        audit(db, user, "rule_save", str(r.id), r.name)
        return RedirectResponse("/rules?msg=Rule+saved", status_code=303)

    @app.post("/rules-reevaluate", dependencies=[Depends(check_csrf)])
    def rules_reevaluate(user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        n = reevaluate_all(db)
        audit(db, user, "rules_reevaluate", None, f"{n} new alerts")
        return RedirectResponse(f"/rules?msg=Re-evaluated+all+studies:+{n}+new+alerts", status_code=303)

    # ------------------------------------------------------------------ devices
    @app.get("/devices", response_class=HTMLResponse)
    def devices(request: Request, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        rows = db.execute(select(Device, func.count(Study.id), func.max(Study.study_datetime))
                          .outerjoin(Study).group_by(Device.id).order_by(Device.category, Device.id)).all()
        return render(request, "devices.html", user, rows=rows)

    @app.post("/devices/{did}", dependencies=[Depends(check_csrf)])
    def device_save(did: int, display_name: str = Form(""), category: str = Form(...), department: str = Form(""),
                    kar_correction: str = Form(""), kap_correction: str = Form(""), calibration_date: str = Form(""),
                    user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        d = db.get(Device, did)
        if not d or category not in ("CT", "XA", "DX"):
            raise HTTPException(400)
        d.display_name, d.department = display_name.strip() or None, department.strip() or None
        cal_changed = False
        for attr, raw in (("kar_correction", kar_correction), ("kap_correction", kap_correction)):
            raw = raw.strip()
            try:
                val = float(raw) if raw else None
            except ValueError:
                raise HTTPException(400, "Calibration factor must be a number")
            if val is not None and not 0.5 <= val <= 1.5:
                raise HTTPException(400, "Calibration factor must be between 0.5 and 1.5 (measured / displayed)")
            if getattr(d, attr) != val:
                setattr(d, attr, val)
                cal_changed = True
        if calibration_date.strip():
            try:
                d.calibration_date = date.fromisoformat(calibration_date.strip())
            except ValueError:
                raise HTTPException(400, "Calibration date must be YYYY-MM-DD")
        if cal_changed:
            from .. import skindose

            for st in db.scalars(select(Study).where(Study.device_id == d.id, Study.modality == "XA")):
                skindose.update_study(db, st)
        if d.category != category:
            d.category = category
            for st in db.scalars(select(Study).where(Study.device_id == d.id, Study.modality != "CT")):
                if category in ("XA", "DX"):
                    st.modality = category
        audit(db, user, "device_save", str(did))
        return RedirectResponse("/devices", status_code=303)

    # ------------------------------------------------------------------ protocol standardisation
    @app.get("/protocols", response_class=HTMLResponse)
    def protocols(request: Request, status: str = "review", modality: str = "", q: str = "", msg: str = "",
                  user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stmt = select(ProtocolMapping)
        if status == "review":
            stmt = stmt.where(ProtocolMapping.status.in_(("unmapped", "suggested", "auto")))
        elif status in ("approved", "ignored", "unmapped", "suggested", "auto"):
            stmt = stmt.where(ProtocolMapping.status == status)
        if modality:
            stmt = stmt.where(ProtocolMapping.modality == modality)
        if q.strip():
            stmt = stmt.where(ProtocolMapping.normalized.ilike(f"%{q.strip().upper()}%"))
        order = {"unmapped": 0, "suggested": 1, "auto": 2, "approved": 3, "ignored": 4}
        rows = sorted(db.scalars(stmt).all(), key=lambda m: (order.get(m.status, 9), -(m.study_count or 0)))
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.modality, StandardProtocol.name)).all()
        counts = dict(db.execute(select(ProtocolMapping.status, func.count()).group_by(ProtocolMapping.status)).all())
        return render(request, "protocols.html", user, rows=rows, stds=stds, counts=counts, msg=msg,
                      f=dict(status=status, modality=modality, q=q))

    @app.post("/protocols", dependencies=[Depends(check_csrf)])
    async def protocols_bulk(request: Request, user: User = Depends(require("physicist")),
                             db: Session = Depends(get_db)):
        form = await request.form()
        action = str(form.get("action", ""))
        back = str(form.get("back", "/protocols"))
        back = back if back.startswith("/protocols") else "/protocols"
        if action == "rematch":
            from ..protocols import rematch_all

            n = rematch_all(db)
            audit(db, user, "protocols_rematch", None, f"{n} changed")
            return RedirectResponse(f"/protocols?msg=Matching+re-run:+{n}+names+changed", status_code=303)
        ids = [int(i) for i in form.getlist("ids")]
        # single-row "map" buttons send row_<id>=<standard id>
        single = str(form.get("single", ""))
        if single:
            ids, action = [int(single)], "map"
        if not ids:
            return RedirectResponse(back, status_code=303)
        std_id = form.get(f"row_{single}") if single else form.get("standard_protocol_id")
        if action == "map" and not std_id:
            return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg=Choose+a+standard+protocol+first",
                                    status_code=303)
        std_id = int(std_id) if std_id else None
        now = datetime.now().replace(microsecond=0)
        n = 0
        for m in db.scalars(select(ProtocolMapping).where(ProtocolMapping.id.in_(ids))):
            if action == "approve" and m.standard_protocol_id:
                m.status = "approved"
            elif action == "map" and std_id:
                sp = db.get(StandardProtocol, std_id)
                if sp is None or sp.modality != m.modality:
                    continue
                m.standard_protocol_id, m.status = std_id, "approved"
            elif action == "ignore":
                m.status, m.standard_protocol_id = "ignored", None
            elif action == "reset":
                from ..protocols import _apply_match

                m.status = "unmapped"
                _apply_match(db, m)
            else:
                continue
            if action != "reset":
                m.reviewed_by, m.reviewed_at = user.username, now
            n += 1
        audit(db, user, f"protocols_{action}", ",".join(map(str, ids))[:120], f"standard={std_id}")
        sep = "&" if "?" in back else "?"
        return RedirectResponse(f"{back}{sep}msg={n}+protocol+name(s)+updated", status_code=303)

    @app.get("/protocols/standard", response_class=HTMLResponse)
    def standard_list(request: Request, msg: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stds = db.scalars(select(StandardProtocol).order_by(StandardProtocol.modality, StandardProtocol.name)).all()
        maps = dict(db.execute(select(ProtocolMapping.standard_protocol_id, func.count()).where(
            ProtocolMapping.status.in_(("approved", "auto"))).group_by(ProtocolMapping.standard_protocol_id)).all())
        studies = dict(db.execute(select(ProtocolMapping.standard_protocol_id, func.count(Study.id))
                                  .join(Study, Study.protocol_mapping_id == ProtocolMapping.id)
                                  .where(ProtocolMapping.status.in_(("approved", "auto")))
                                  .group_by(ProtocolMapping.standard_protocol_id)).all())
        return render(request, "standard_protocols.html", user, stds=stds, maps=maps, studies=studies, msg=msg)

    @app.get("/protocols/standard/{sid}", response_class=HTMLResponse)
    def standard_edit(request: Request, sid: str, user: User = Depends(require("physicist")),
                      db: Session = Depends(get_db)):
        from ..protocols import CONTRAST_WORDS, REGION_WORDS, TAG_WORDS

        sp = StandardProtocol(modality="CT", regions=[], tags=[], synonyms=[], active=True) if sid == "new" \
            else db.get(StandardProtocol, int(sid))
        if sp is None:
            raise HTTPException(404)
        variants = [] if sid == "new" else db.scalars(select(ProtocolMapping).where(
            ProtocolMapping.standard_protocol_id == sp.id).order_by(ProtocolMapping.study_count.desc())).all()
        from ..ecqm import category_choices

        return render(request, "standard_edit.html", user, sp=sp, sid=sid, regions=sorted(REGION_WORDS),
                      tags=sorted(TAG_WORDS), variants=variants, cms_choices=category_choices())

    @app.post("/protocols/standard/{sid}", dependencies=[Depends(check_csrf)])
    async def standard_save(request: Request, sid: str, user: User = Depends(require("physicist")),
                            db: Session = Depends(get_db)):
        from ..protocols import REGION_WORDS, TAG_WORDS, rematch_all

        form = await request.form()
        sp = StandardProtocol() if sid == "new" else db.get(StandardProtocol, int(sid))
        if sp is None:
            raise HTTPException(404)

        def f(k):
            v = str(form.get(k, "")).strip()
            return float(v) if v else None

        sp.name = str(form.get("name", "")).strip() or "Unnamed protocol"
        sp.modality = "CT" if form.get("modality") == "CT" else "XA"
        sp.code = str(form.get("code", "")).strip() or None
        sp.regions = [r for r in form.getlist("regions") if r in REGION_WORDS]
        sp.tags = [t for t in form.getlist("tags") if t in TAG_WORDS]
        sp.contrast = str(form.get("contrast") or "") or None
        sp.synonyms = [x.strip() for x in str(form.get("synonyms", "")).splitlines() if x.strip()]
        sp.drl_ctdivol_mgy, sp.drl_dlp_mgycm = f("drl_ctdivol_mgy"), f("drl_dlp_mgycm")
        sp.drl_kar_gy, sp.drl_kap_gycm2 = f("drl_kar_gy"), f("drl_kap_gycm2")
        sp.drl_source = str(form.get("drl_source", "")).strip() or None
        sp.radlex_rpid = str(form.get("radlex_rpid", "")).strip()[:16] or None
        rg = str(form.get("registry_group", ""))
        sp.registry_group = rg if rg in ("head", "abdomen_pelvis") else None
        from ..ecqm import CATEGORIES as CMS_CATS

        cc = str(form.get("cms_category", ""))
        sp.cms_category = cc if cc in CMS_CATS else None
        new_ref = f("noise_ref_hu")
        if new_ref != sp.noise_ref_hu:
            sp.noise_ref_hu = new_ref
            sp.noise_ref_source = (str(form.get("noise_ref_source", "")).strip()[:255] or
                                   f"Entered by {user.username} ({date.today()})") if new_ref else None
        sp.active = bool(form.get("active"))
        sp.expected_high = bool(form.get("expected_high"))
        ef = f("expected_factor")
        sp.expected_factor = max(1.0, min(10.0, ef)) if ef else None
        if sid == "new":
            db.add(sp)
        db.flush()
        n = rematch_all(db)
        audit(db, user, "standard_protocol_save", str(sp.id), sp.name)
        return RedirectResponse(f"/protocols/standard?msg=Saved.+{n}+unreviewed+names+re-matched", status_code=303)

    # ------------------------------------------------------------------ dose reports and letters
    from .. import letters as L

    @app.get("/documents", response_class=HTMLResponse)
    def documents(request: Request, status: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stmt = select(GeneratedDocument).order_by(GeneratedDocument.created_at.desc())
        if status:
            stmt = stmt.where(GeneratedDocument.status == status)
        rows = db.scalars(stmt.limit(500)).all()
        tpls = db.scalars(select(LetterTemplate).order_by(LetterTemplate.name)).all()
        return render(request, "documents.html", user, rows=rows, tpls=tpls, status=status)

    @app.get("/studies/{study_id}/documents/new", response_class=HTMLResponse)
    def document_new(request: Request, study_id: int, template: int | None = None, alert: int | None = None,
                     user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        st = db.get(Study, study_id)
        if not st:
            raise HTTPException(404)
        tpls = db.scalars(select(LetterTemplate).where(LetterTemplate.active.is_(True))
                          .order_by(LetterTemplate.name)).all()
        al = db.get(Alert, alert) if alert else None
        if al is None:
            al = next((a for a in st.alerts if a.requires_followup), None)
        chosen = db.get(LetterTemplate, template) if template else (tpls[0] if tpls else None)
        preview, error = None, None
        if chosen is not None:
            try:
                preview = L.render(chosen.body, L.build_context(db, st, al, user.username))
            except L.TemplateError as e:
                error = str(e)
        return render(request, "document_new.html", user, s=st, tpls=tpls, chosen=chosen, alert=al,
                      preview=preview, error=error)

    @app.post("/studies/{study_id}/documents", dependencies=[Depends(check_csrf)])
    def document_create(study_id: int, template_id: int = Form(...), alert_id: str = Form(""),
                        user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        st = db.get(Study, study_id)
        tpl = db.get(LetterTemplate, template_id)
        if not st or not tpl:
            raise HTTPException(404)
        al = db.get(Alert, int(alert_id)) if alert_id.strip().isdigit() else None
        try:
            doc = L.generate(db, tpl, st, al, user.username)
        except L.TemplateError as e:
            raise HTTPException(400, f"Template error: {e}")
        audit(db, user, "document_create", str(doc.id), f"{tpl.name} for study {st.id}")
        return RedirectResponse(f"/documents/{doc.id}", status_code=303)

    @app.get("/documents/{doc_id}", response_class=HTMLResponse)
    def document_view(request: Request, doc_id: int, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        doc = db.get(GeneratedDocument, doc_id)
        if not doc:
            raise HTTPException(404)
        audit(db, user, "document_view", str(doc_id))
        return render(request, "document.html", user, d=doc, html=Markup(doc.html))

    @app.post("/documents/{doc_id}", dependencies=[Depends(check_csrf)])
    def document_update(doc_id: int, action: str = Form(...), notes: str = Form(""),
                        user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        doc = db.get(GeneratedDocument, doc_id)
        if not doc:
            raise HTTPException(404)
        now = datetime.now().replace(microsecond=0)
        if action == "notes" and doc.status == "draft":
            doc.notes = notes.strip() or None
        elif action == "finalize" and doc.status == "draft":
            doc.notes = notes.strip() or doc.notes
            doc.status, doc.finalized_by, doc.finalized_at = "final", user.username, now
        elif action == "sent" and doc.status == "final":
            doc.status, doc.sent_at = "sent", now
        elif action == "printed":
            pass
        else:
            raise HTTPException(400, "Action not allowed in this state")
        audit(db, user, f"document_{action}", str(doc_id))
        return RedirectResponse(f"/documents/{doc_id}", status_code=303)

    @app.get("/letters/templates", response_class=HTMLResponse)
    def letter_templates(request: Request, msg: str = "", user: User = Depends(ui_user),
                         db: Session = Depends(get_db)):
        tpls = db.scalars(select(LetterTemplate).order_by(LetterTemplate.name)).all()
        return render(request, "letter_templates.html", user, tpls=tpls, msg=msg)

    @app.get("/letters/templates/{tid}", response_class=HTMLResponse)
    def letter_template_edit(request: Request, tid: str, user: User = Depends(require("physicist")),
                             db: Session = Depends(get_db)):
        t = LetterTemplate(name="", audience="patient", body="", active=True) if tid == "new" \
            else db.get(LetterTemplate, int(tid))
        if t is None:
            raise HTTPException(404)
        preview, error = None, None
        if t.body:
            try:
                preview = L.preview_sample(db, t.body)
            except L.TemplateError as e:
                error = str(e)
        return render(request, "letter_template_edit.html", user, t=t, tid=tid, preview=preview, error=error,
                      fields=L.TEMPLATE_FIELDS)

    @app.post("/letters/templates/{tid}", dependencies=[Depends(check_csrf)])
    def letter_template_save(request: Request, tid: str, name: str = Form(...), audience: str = Form("patient"),
                             description: str = Form(""), body: str = Form(...), active: str = Form(""),
                             user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        t = LetterTemplate() if tid == "new" else db.get(LetterTemplate, int(tid))
        if t is None:
            raise HTTPException(404)
        problem = L.check_template(body)
        if problem is None:
            try:
                L.preview_sample(db, body)
            except L.TemplateError as e:
                problem = str(e)
        if problem:
            t2 = LetterTemplate(name=name, audience=audience, description=description, body=body, active=bool(active))
            return render(request, "letter_template_edit.html", user, t=t2, tid=tid, preview=None, error=problem,
                          fields=L.TEMPLATE_FIELDS)
        t.name, t.description, t.body, t.active = name.strip()[:128], description.strip()[:255] or None, body, bool(active)
        t.audience = audience if audience in ("patient", "physician", "physicist") else "patient"
        t.updated_by = user.username
        if tid == "new":
            db.add(t)
        db.flush()
        audit(db, user, "letter_template_save", str(t.id), t.name)
        return RedirectResponse("/letters/templates?msg=Template+saved", status_code=303)

    # ------------------------------------------------------------------ benchmarking
    from .. import benchmark as B

    def _salt() -> str:
        import hashlib

        return hashlib.sha256(("dosetrack-export|" + s.secret_key).encode()).hexdigest()[:24]

    def _period(period: str, date_from: str, date_to: str):
        periods = B.reporting_periods()
        d1, d2 = _parse_date(date_from), _parse_date(date_to)
        if d1 and d2:
            return periods, d1, d2, "custom"
        idx = int(period) if period.isdigit() and int(period) < len(periods) else 0
        return periods, periods[idx][1], periods[idx][2], str(idx)

    @app.get("/benchmarks", response_class=HTMLResponse)
    def benchmarks_page(request: Request, period: str = "0", date_from: str = "", date_to: str = "",
                        msg: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        periods, d1, d2, sel = _period(period, date_from, date_to)
        rep = B.leapfrog_report(db, d1, d2)
        n_grouped = db.scalar(select(func.count()).select_from(StandardProtocol).where(
            StandardProtocol.registry_group.is_not(None))) or 0
        return render(request, "benchmarks.html", user, rep=rep, periods=periods, sel=sel, d1=d1, d2=d2,
                      msg=msg, strata=B.AGE_STRATA, exams=B.EXAMS, n_grouped=n_grouped, tab="leapfrog")

    @app.post("/benchmarks/leapfrog/thresholds", dependencies=[Depends(check_csrf)])
    async def leapfrog_thresholds(request: Request, user: User = Depends(require("physicist")),
                                  db: Session = Depends(get_db)):
        form = await request.form()
        existing = B.benchmarks(db)
        source = str(form.get("source", "")).strip()[:255] or None
        n = 0
        for exam, _, _ in B.EXAMS:
            for label, _, _ in B.AGE_STRATA:
                raw = str(form.get(f"bm|{exam}|{label}", "")).strip()
                val = float(raw) if raw else None
                b = existing.get((exam, label))
                if b is None:
                    if val is None:
                        continue
                    b = RegistryBenchmark(program="leapfrog", exam=exam, age_group=label, metric="dlp_p75")
                    db.add(b)
                b.value, b.updated_by = val, user.username
                if source:
                    b.source = source
                n += 1
        audit(db, user, "benchmarks_save", "leapfrog", f"{n} values")
        return RedirectResponse("/benchmarks?msg=Benchmarks+saved", status_code=303)

    @app.get("/benchmarks/leapfrog.csv")
    def leapfrog_csv(period: str = "0", date_from: str = "", date_to: str = "", user: User = Depends(ui_user),
                     db: Session = Depends(get_db)):
        _, d1, d2, _ = _period(period, date_from, date_to)
        audit(db, user, "export_leapfrog", f"{d1}..{d2}")
        return _text_download(B.leapfrog_csv(B.leapfrog_report(db, d1, d2)), f"leapfrog_ped_ct_{d1}_{d2}.csv")

    @app.get("/benchmarks/leapfrog-exams.csv")
    def leapfrog_exams_csv(period: str = "0", date_from: str = "", date_to: str = "",
                           user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        _, d1, d2, _ = _period(period, date_from, date_to)
        audit(db, user, "export_leapfrog_exams", f"{d1}..{d2}")
        return _text_download(B.leapfrog_exams_csv(db, d1, d2, _salt()), f"leapfrog_exams_{d1}_{d2}.csv")

    @app.get("/benchmarks/facilities", response_class=HTMLResponse)
    def benchmarks_facilities(request: Request, date_from: str = "", date_to: str = "", adults: str = "1",
                              user: User = Depends(ui_user), db: Session = Depends(get_db)):
        d2 = _parse_date(date_to) or date.today()
        d1 = _parse_date(date_from) or date(d2.year - 1, d2.month, min(d2.day, 28))
        rows = B.facility_comparison(db, d1, d2, adults_only=adults == "1")
        return render(request, "benchmarks_facilities.html", user, rows=rows, d1=d1, d2=d2, adults=adults,
                      tab="facilities")

    @app.get("/benchmarks/dir", response_class=HTMLResponse)
    def benchmarks_dir(request: Request, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT",
                                                         StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.name)).all()
        devices = db.scalars(select(Device).where(Device.category == "CT").order_by(Device.display_name)).all()
        d2 = date.today()
        return render(request, "benchmarks_dir.html", user, stds=stds, devices=devices, tab="dir",
                      d1=date(d2.year, 1, 1) if d2.month > 1 else date(d2.year - 1, 1, 1), d2=d2)

    @app.get("/benchmarks/dir.csv")
    def benchmarks_dir_csv(date_from: str = "", date_to: str = "", device: str = "",
                           user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        d2 = _parse_date(date_to) or date.today()
        d1 = _parse_date(date_from) or (d2.replace(day=1))
        audit(db, user, "export_dir", f"{d1}..{d2}")
        return _text_download(B.dir_export_csv(db, d1, d2, _salt(), int(device) if device.isdigit() else None),
                              f"ct_dose_dir_export_{d1}_{d2}.csv")

    def _text_download(text: str, filename: str):
        return StreamingResponse(iter([text]), media_type="text/csv",
                                 headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    # ------------------------------------------------------------------ CT quality: CMS1074 and image noise
    from .. import ecqm as Q

    def _q_dates(date_from: str, date_to: str) -> tuple[date, date]:
        d2 = _parse_date(date_to) or date.today()
        d1 = _parse_date(date_from) or date(d2.year - 1, d2.month, min(d2.day, 28))
        return d1, d2

    @app.get("/quality", response_class=HTMLResponse)
    def quality_cms(request: Request, date_from: str = "", date_to: str = "", device: str = "", msg: str = "",
                    user: User = Depends(ui_user), db: Session = Depends(get_db)):
        d1, d2 = _q_dates(date_from, date_to)
        dev = int(device) if device.isdigit() else None
        rep = Q.report(db, d1, d2, dev)
        failing = Q.failing_studies(db, d1, d2, dev, limit=50)
        devices = db.scalars(select(Device).where(Device.category == "CT").order_by(Device.display_name)).all()
        return render(request, "quality_cms.html", user, rep=rep, failing=failing, d1=d1, d2=d2, device=device,
                      devices=devices, cats=Q.CATEGORIES, spec_url=Q.SPEC_URL, msg=msg, tab="cms")

    @app.get("/quality/cms1074.csv")
    def quality_cms_csv(date_from: str = "", date_to: str = "", device: str = "",
                        user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        d1, d2 = _q_dates(date_from, date_to)
        Q.report(db, d1, d2, int(device) if device.isdigit() else None)  # refresh categories
        audit(db, user, "export_cms1074", f"{d1}..{d2}")
        return _text_download(Q.export_csv(db, d1, d2, int(device) if device.isdigit() else None),
                              f"cms1074_ct_{d1}_{d2}.csv")

    @app.get("/quality/settings", response_class=HTMLResponse)
    def quality_settings(request: Request, msg: str = "", user: User = Depends(ui_user),
                         db: Session = Depends(get_db)):
        prm = Q.params(db)
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT",
                                                         StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.name)).all()
        return render(request, "quality_settings.html", user, cats=Q.CATEGORIES, prm=prm, stds=stds, msg=msg,
                      tab="settings")

    @app.post("/quality/settings", dependencies=[Depends(check_csrf)])
    async def quality_settings_save(request: Request, user: User = Depends(require("physicist")),
                                    db: Session = Depends(get_db)):
        from ..models import CmsCategoryParam

        form = await request.form()
        prm = Q.params(db)
        changed = []
        try:
            for code, cat in Q.CATEGORIES.items():
                if cat.beta_per_mm is None:
                    continue
                b, dk = str(form.get(f"beta|{code}", "")).strip(), str(form.get(f"dk|{code}", "")).strip()
                if not b or not dk:
                    continue
                b, dk = float(b), float(dk)
                if not (0 <= b <= 0.05 and 5 <= dk <= 50):
                    raise ValueError(f"{cat.name}: coefficient must be 0-0.05 per mm and diameter 5-50 cm")
                p = prm.get(code) or CmsCategoryParam(code=code, beta_per_mm=b, expected_diameter_cm=dk)
                if code not in prm:
                    db.add(p)
                if (p.beta_per_mm, p.expected_diameter_cm) != (b, dk) or code not in prm:
                    changed.append(f"{code}: beta {p.beta_per_mm}->{b}, dk {p.expected_diameter_cm}->{dk}")
                    p.beta_per_mm, p.expected_diameter_cm = b, dk
                    p.source = str(form.get("source", "")).strip()[:255] or f"Edited by {user.username}"
                    p.updated_by, p.updated_at = user.username, datetime.now().replace(microsecond=0)
            for sp in db.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT")):
                key = f"cat|{sp.id}"
                if key in form:
                    v = str(form.get(key))
                    v = v if v in Q.CATEGORIES else None
                    if v != sp.cms_category:
                        changed.append(f"{sp.name}: {sp.cms_category}->{v}")
                        sp.cms_category = v
        except ValueError as e:
            return RedirectResponse(f"/quality/settings?msg={str(e)[:200]}", status_code=303)
        db.flush()
        n = Q.recompute_all(db)
        audit(db, user, "cms1074_settings", "cms1074", "; ".join(changed)[:4000] or "no change")
        return RedirectResponse(f"/quality/settings?msg=Saved+{len(changed)}+changes,+{n}+CT+exams+recalculated",
                                status_code=303)

    @app.get("/quality/noise", response_class=HTMLResponse)
    def quality_noise(request: Request, days: int = 365, msg: str = "", user: User = Depends(ui_user),
                      db: Session = Depends(get_db)):
        from .. import imagequality

        rows = imagequality.protocol_quality(db, days=days)
        return render(request, "quality_noise.html", user, rows=rows, days=days, msg=msg, tab="noise",
                      tol=int(imagequality.NOISE_TOLERANCE * 100))

    @app.post("/quality/noise", dependencies=[Depends(check_csrf)])
    async def quality_noise_save(request: Request, user: User = Depends(require("physicist")),
                                 db: Session = Depends(get_db)):
        from .. import imagequality

        form = await request.form()
        sp = db.get(StandardProtocol, int(form.get("sp_id", 0) or 0))
        if sp is None:
            raise HTTPException(404)
        before = sp.noise_ref_hu
        if form.get("action") == "median":
            v = imagequality.set_reference_from_median(db, sp)
            if v is None:
                return RedirectResponse("/quality/noise?msg=Need+at+least+10+exams+with+measured+noise",
                                        status_code=303)
        elif form.get("action") == "clear":
            sp.noise_ref_hu = sp.noise_ref_source = None
        else:
            try:
                v = float(form.get("noise_ref_hu", ""))
            except ValueError:
                return RedirectResponse("/quality/noise?msg=Enter+a+number", status_code=303)
            if not 1 <= v <= 200:
                return RedirectResponse("/quality/noise?msg=Reference+must+be+1-200+HU", status_code=303)
            sp.noise_ref_hu = v
            sp.noise_ref_source = str(form.get("source", "")).strip()[:255] or f"Entered by {user.username} ({date.today()})"
        audit(db, user, "noise_reference_set", str(sp.id), f"{sp.name}: {before} -> {sp.noise_ref_hu}")
        return RedirectResponse(f"/quality/noise?msg=Reference+saved+for+{sp.name.replace(' ', '+')}",
                                status_code=303)

    # ------------------------------------------------------------------ fleet, drift, protocol library
    from .. import fleet as FL
    from .. import library as LIB

    @app.get("/fleet", response_class=HTMLResponse)
    def fleet_page(request: Request, metric: str = "ctdivol_norm", days: int = 180, adults: str = "1",
                   user: User = Depends(ui_user), db: Session = Depends(get_db)):
        grid = FL.fleet_grid(db, days=min(max(days, 30), 730), metric=metric, adults_only=adults == "1")
        open_signals = db.scalar(select(func.count()).select_from(FleetSignal).where(FleetSignal.status == "open")) or 0
        return render(request, "fleet.html", user, grid=grid, metrics=FL.METRICS, metric=grid["metric"].key,
                      days=days, adults=adults, open_signals=open_signals, tab="fleet")

    @app.get("/fleet/chart", response_class=HTMLResponse)
    def fleet_chart(request: Request, device: int, sp: int, metric: str = "ctdivol_norm", weeks: int = 52,
                    user: User = Depends(ui_user), db: Session = Depends(get_db)):
        dev, std = db.get(Device, device), db.get(StandardProtocol, sp)
        if dev is None or std is None:
            raise HTTPException(404)
        metric = metric if metric in FL.METRICS else "ctdivol_norm"
        data = FL.chart_data(db, device, sp, metric, min(max(weeks, 12), 156))
        cc = data["cc"]
        js = {"labels": [p["week"].isoformat() for p in data["series"]],
              "values": [round(p["median"], 2) for p in data["series"]], "n": [p["n"] for p in data["series"]],
              "flags": [bool(p["rules"]) for p in cc["points"]] if cc else [False] * len(data["series"]),
              "centre": cc["centre"] if cc else None, "ucl": cc["ucl"] if cc else None, "lcl": cc["lcl"] if cc else None,
              "changes": [{"week": (c.changed_on - timedelta(days=c.changed_on.weekday())).isoformat(),
                           "text": f"{c.changed_on}: {c.description}"} for c in data["changes"]],
              "unit": data["metric"].unit, "metric": data["metric"].label}
        signals = db.scalars(select(FleetSignal).where(FleetSignal.device_id == device,
                                                       FleetSignal.standard_protocol_id == sp)
                             .order_by(FleetSignal.week_start.desc())).all()
        return render(request, "fleet_chart.html", user, dev=dev, std=std, data=data, cc=cc, js=js,
                      metrics=FL.METRICS, metric=metric, weeks=weeks, signals=signals, rules=FL.RULE_LABELS,
                      kinds=LIB.CHANGE_KINDS, today=date.today().isoformat(), tab="fleet")

    @app.get("/fleet/drift", response_class=HTMLResponse)
    def fleet_drift(request: Request, status: str = "open", msg: str = "", user: User = Depends(ui_user),
                    db: Session = Depends(get_db)):
        q = select(FleetSignal).options(joinedload(FleetSignal.device), joinedload(FleetSignal.standard_protocol))
        if status in ("open", "acknowledged", "resolved"):
            q = q.where(FleetSignal.status == status)
        sigs = db.scalars(q.order_by(FleetSignal.week_start.desc(), FleetSignal.id.desc()).limit(300)).unique().all()
        return render(request, "fleet_drift.html", user, sigs=sigs, status=status, msg=msg, metrics=FL.METRICS,
                      rules=FL.RULE_LABELS, tab="drift")

    @app.post("/fleet/drift", dependencies=[Depends(check_csrf)])
    async def fleet_drift_action(request: Request, user: User = Depends(require("physicist")),
                                 db: Session = Depends(get_db)):
        form = await request.form()
        if form.get("action") == "scan":
            new = FL.scan_signals(db)
            sent = FL.notify_signals(new)
            audit(db, user, "drift_scan", "fleet", f"{len(new)} new, {sent} notified")
            return RedirectResponse(f"/fleet/drift?msg={len(new)}+new+signal(s)", status_code=303)
        sig = db.get(FleetSignal, int(form.get("id", 0) or 0))
        if sig is None:
            raise HTTPException(404)
        new_status = str(form.get("status", ""))
        if new_status in ("open", "acknowledged", "resolved"):
            sig.status = new_status
        note = str(form.get("note", "")).strip()[:2000]
        if note:
            sig.note = ((sig.note or "") + f"\n[{date.today()} {user.username}] {note}").strip()
        sig.handled_by = user.username
        audit(db, user, "drift_signal", str(sig.id), f"{new_status} {note}"[:500])
        back = str(form.get("back") or "/fleet/drift")
        return RedirectResponse(back if back.startswith("/fleet") else "/fleet/drift", status_code=303)

    @app.get("/library", response_class=HTMLResponse)
    def library_page(request: Request, device: str = "", retired: str = "", flag: str = "", msg: str = "",
                     user: User = Depends(ui_user), db: Session = Depends(get_db)):
        if db.scalar(select(func.count()).select_from(ScannerProtocol)) == 0:
            LIB.refresh(db)
        lib = LIB.library(db, int(device) if device.isdigit() else None, show_retired=bool(retired))
        rows = [r for r in lib["rows"] if not flag or any(k == flag for k, _ in r["flags"])]
        devices = db.scalars(select(Device).where(Device.category == "CT").order_by(Device.display_name)).all()
        return render(request, "library.html", user, lib=lib, rows=rows, devices=devices, device=device,
                      retired=retired, flag=flag, msg=msg, statuses=LIB.STATUS_LABELS, tab="library")

    @app.post("/library", dependencies=[Depends(check_csrf)])
    async def library_action(request: Request, user: User = Depends(require("physicist")),
                             db: Session = Depends(get_db)):
        form = await request.form()
        if form.get("action") == "refresh":
            n = LIB.refresh(db)
            return RedirectResponse(f"/library?msg=Refreshed+{n}+scanner+protocols", status_code=303)
        p = db.get(ScannerProtocol, int(form.get("id", 0) or 0))
        if p is None:
            raise HTTPException(404)
        old = p.status
        LIB.set_status(db, p, str(form.get("status", p.status)), user.username,
                       str(form.get("note", "")).strip()[:1000] or None)
        audit(db, user, "scanner_protocol_status", str(p.id), f"{p.name}: {old} -> {p.status}")
        return RedirectResponse(f"/library?msg=Saved+{p.name.replace(' ', '+')[:60]}#sp{p.id}", status_code=303)

    @app.get("/library.csv")
    def library_csv(user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        audit(db, user, "export_library", "library")
        return _text_download(LIB.export_csv(db), f"ct_protocol_library_{date.today()}.csv")

    @app.get("/library/changes", response_class=HTMLResponse)
    def changes_page(request: Request, msg: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        changes = db.scalars(select(ProtocolChange).options(joinedload(ProtocolChange.device),
                                                            joinedload(ProtocolChange.standard_protocol))
                             .order_by(ProtocolChange.changed_on.desc(), ProtocolChange.id.desc()).limit(500)).unique().all()
        devices = db.scalars(select(Device).where(Device.category == "CT").order_by(Device.display_name)).all()
        stds = db.scalars(select(StandardProtocol).where(StandardProtocol.modality == "CT",
                                                         StandardProtocol.active.is_(True))
                          .order_by(StandardProtocol.name)).all()
        return render(request, "library_changes.html", user, changes=changes, devices=devices, stds=stds,
                      kinds=LIB.CHANGE_KINDS, today=date.today().isoformat(), msg=msg, tab="changes")

    @app.post("/library/changes", dependencies=[Depends(check_csrf)])
    async def change_save(request: Request, user: User = Depends(require("physicist")),
                          db: Session = Depends(get_db)):
        form = await request.form()
        desc = str(form.get("description", "")).strip()[:4000]
        if not desc:
            return RedirectResponse("/library/changes?msg=Describe+the+change", status_code=303)
        cid = form.get("id")
        ch = db.get(ProtocolChange, int(cid)) if cid else ProtocolChange(created_by=user.username)
        if ch is None:
            raise HTTPException(404)
        ch.changed_on = _parse_date(str(form.get("changed_on", ""))) or date.today()
        ch.device_id = int(form.get("device_id")) if str(form.get("device_id", "")).isdigit() else None
        ch.standard_protocol_id = int(form.get("standard_protocol_id")) if str(form.get("standard_protocol_id", "")).isdigit() else None
        kind = str(form.get("kind", "other"))
        ch.kind = kind if kind in LIB.CHANGE_KINDS else "other"
        ch.description, ch.reason = desc, str(form.get("reason", "")).strip()[:4000] or None
        ch.expected_effect = str(form.get("expected_effect", "")).strip()[:255] or None
        st = str(form.get("status", "done"))
        ch.status = st if st in ("planned", "done", "verified") else "done"
        if str(form.get("signal_id", "")).isdigit():
            ch.signal_id = int(form.get("signal_id"))
            sig = db.get(FleetSignal, ch.signal_id)
            if sig and sig.status == "open":
                sig.status = "acknowledged"
                sig.note = ((sig.note or "") + f"\n[{date.today()} {user.username}] Corrective action logged: {desc[:200]}").strip()
        if not cid:
            db.add(ch)
        db.flush()
        audit(db, user, "protocol_change", str(ch.id), desc[:500])
        back = str(form.get("back") or "/library/changes?msg=Change+logged")
        return RedirectResponse(back if back.startswith(("/library", "/fleet")) else "/library/changes",
                                status_code=303)

    # ------------------------------------------------------------------ utilization and simulator
    @app.get("/utilization", response_class=HTMLResponse)
    def utilization_page(request: Request, modality: str = "CT", date_from: str = "", date_to: str = "",
                         device: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from .. import utilization as U

        modality = modality if modality in ("CT", "XA") else "CT"
        d2 = _parse_date(date_to) or date.today()
        d1 = _parse_date(date_from) or (d2 - timedelta(days=89))
        rep = U.report(db, d1, d2, modality, int(device) if device.isdigit() else None,
                       open_hours=get_settings().utilization_open_hours)
        devices = db.scalars(select(Device).where(Device.category == modality).order_by(Device.display_name)).all()
        hmax = max((v for row in rep["heat"] for v in row), default=0) or 1
        return render(request, "utilization.html", user, rep=rep, d1=d1, d2=d2, modality=modality, device=device,
                      devices=devices, hmax=hmax, open_hours=get_settings().utilization_open_hours)

    @app.get("/simulator", response_class=HTMLResponse)
    def simulator_page(request: Request, study: str = "", user: User = Depends(ui_user),
                       db: Session = Depends(get_db)):
        from .. import simulator as SIM

        params = dict(request.query_params)
        base = None
        st = db.get(Study, int(study)) if study.isdigit() else None
        if st is not None and st.modality == "CT":
            base = SIM.from_study(st)
        if base is None:
            base = SIM.typical(params.get("base_region") if params.get("base_region") in SIM.REGIONS else "abdpel")
        sc = SIM.parse(params, base) if "kvp" in params else base.scenario()
        res = SIM.evaluate(base, sc)
        from ..organdose import ORGAN_LABELS
        from ..ecqm import category_choices

        return render(request, "simulator.html", user, res=res, base=base, sc=sc, sim=SIM, study=st,
                      organ_labels=ORGAN_LABELS, cms_choices=category_choices(), tab="simulator")

    # ------------------------------------------------------------------ analytics
    @app.get("/analytics", response_class=HTMLResponse)
    def analytics(request: Request, modality: str = "CT", date_from: str = "", date_to: str = "", device: str = "",
                  group: str = "standard", adults: str = "", user: User = Depends(ui_user),
                  db: Session = Depends(get_db)):
        modality = modality if modality in ("XA", "CT", "DX") else "CT"
        group = "raw" if group == "raw" else "standard"
        rows = protocol_stats(db, modality, _parse_date(date_from), _parse_date(date_to), device or None, group,
                              adults_only=bool(adults))
        devices = db.scalars(select(Device).order_by(Device.station_name)).all()
        to_review = db.scalar(select(func.count()).select_from(ProtocolMapping).where(
            ProtocolMapping.status.in_(("unmapped", "suggested")))) or 0
        return render(request, "analytics.html", user, rows=rows, modality=modality, devices=devices, group=group,
                      to_review=to_review, f=dict(date_from=date_from, date_to=date_to, device=device, adults=adults))

    # ------------------------------------------------------------------ upload
    @app.get("/upload", response_class=HTMLResponse)
    def upload_form(request: Request, user: User = Depends(require("physicist"))):
        s = get_settings()
        return render(request, "upload.html", user, results=None, s=s)

    @app.post("/upload", response_class=HTMLResponse, dependencies=[Depends(check_csrf)])
    async def upload(request: Request, files: list[UploadFile] = File(...),
                     user: User = Depends(require("physicist"))):
        results = []
        for f in files:
            data = await f.read()
            res = ingest_bytes(data, f"upload:{user.username}")
            results.append((f.filename, res))
        return render(request, "upload.html", user, results=results, s=get_settings())

    # ------------------------------------------------------------------ system
    @app.get("/system", response_class=HTMLResponse)
    def system(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        received = db.scalars(select(ReceivedObject).order_by(ReceivedObject.id.desc()).limit(200)).all()
        counts = dict(db.execute(select(ReceivedObject.status, func.count()).group_by(ReceivedObject.status)).all())
        logs = db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(100)).all()
        pacs_runs = db.scalars(select(PacsQuery).order_by(PacsQuery.id.desc()).limit(20)).all()
        return render(request, "system.html", user, received=received, counts=counts, logs=logs, s=get_settings(),
                      pacs_runs=pacs_runs, msg=request.query_params.get("msg"), today=date.today().isoformat())

    @app.post("/system/pacs", dependencies=[Depends(check_csrf)])
    def system_pacs(action: str = Form(...), date_from: str = Form(""), date_to: str = Form(""),
                    user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..pacs import PacsError, echo, run_query

        if action == "echo":
            try:
                ok = echo()
                msg = "PACS answered the connection test (C-ECHO OK)" if ok else "PACS refused the C-ECHO"
            except Exception as e:
                msg = f"PACS connection failed: {e}"
            audit(db, user, "pacs_echo", None, msg)
            return RedirectResponse(f"/system?msg={msg}", status_code=303)
        d1 = _parse_date(date_from) or date.today()
        d2 = _parse_date(date_to) or date.today()
        if d2 < d1 or (d2 - d1).days > 366:
            raise HTTPException(400, "Pick a date range of at most one year")

        def job():
            try:
                run_query(d1, d2, f"manual:{user.username}")
            except PacsError as e:
                log.warning("Manual PACS query: %s", e)

        threading.Thread(target=job, daemon=True, name="pacs-manual").start()
        audit(db, user, "pacs_query", f"{d1}..{d2}")
        return RedirectResponse("/system?msg=PACS query started; refresh to see progress", status_code=303)

    # ------------------------------------------------------------------ organ dose method (v0.10)
    @app.get("/settings/organ-dose", response_class=HTMLResponse)
    def organ_method_page(request: Request, user: User = Depends(ui_user), db: Session = Depends(get_db)):
        from ..models import AppSetting
        from ..organdose import default_method
        from ..organdose_size import METHODS

        row = db.get(AppSetting, "organ_dose_method")
        counts = dict(db.execute(select(Study.organ_dose_method, func.count()).where(Study.modality == "CT")
                                 .group_by(Study.organ_dose_method)).all())
        return render(request, "organ_method.html", user, methods=METHODS, current=default_method(db), row=row,
                      overrides=sum(v for k, v in counts.items() if k), msg=request.query_params.get("msg"),
                      running=_recalc_state.get("running"), last=_recalc_state.get("last"))

    _recalc_state: dict = {}

    def _recalc_all():
        from ..db import session_scope
        from ..organdose import update_study as organ_update

        _recalc_state["running"] = True
        n = 0
        try:
            with session_scope() as s2:
                ids = list(s2.scalars(select(Study.id).where(Study.modality == "CT")))
            for i in range(0, len(ids), 200):
                with session_scope() as s2:
                    for st in s2.scalars(select(Study).where(Study.id.in_(ids[i:i + 200]))):
                        organ_update(st)
                        n += 1
            _recalc_state["last"] = f"{n} CT studies recalculated at {datetime.now():%H:%M}"
        except Exception:
            log.exception("Organ dose recalculation failed")
            _recalc_state["last"] = f"failed after {n} studies (see the log)"
        finally:
            _recalc_state["running"] = False

    @app.post("/settings/organ-dose", dependencies=[Depends(check_csrf)])
    def organ_method_save(method: str = Form(...), recalc: str = Form(""), user: User = Depends(require("physicist")),
                          db: Session = Depends(get_db)):
        from ..models import AppSetting
        from ..organdose import default_method
        from ..organdose_size import METHODS

        if method not in METHODS:
            raise HTTPException(400, "Unknown method")
        old = default_method(db)
        row = db.get(AppSetting, "organ_dose_method") or AppSetting(key="organ_dose_method")
        row.value, row.updated_by, row.updated_at = method, user.username, datetime.now()
        db.add(row)
        audit(db, user, "organ_dose_method", method, f"default changed from {old} to {method}")
        db.commit()
        msg = f"Default organ dose method: {METHODS[method]['label']}"
        if recalc and not _recalc_state.get("running"):
            threading.Thread(target=_recalc_all, daemon=True, name="organ-recalc").start()
            msg += ". Recalculating stored CT studies in the background (new studies use it at once)."
        return RedirectResponse(f"/settings/organ-dose?msg={msg}", status_code=303)

    @app.post("/studies/{study_id}/organ-method", dependencies=[Depends(check_csrf)])
    def study_organ_method(study_id: int, method: str = Form(""), user: User = Depends(require("physicist")),
                           db: Session = Depends(get_db)):
        from ..organdose import update_study as organ_update
        from ..organdose_size import METHODS

        st = db.get(Study, study_id)
        if st is None or st.modality != "CT":
            raise HTTPException(404)
        if method and method not in METHODS:
            raise HTTPException(400, "Unknown method")
        before = (st.organ_doses or {}).get("selected_method")
        st.organ_dose_method = method or None
        organ_update(st)
        audit(db, user, "study_organ_method", str(study_id),
              f"{before} -> {(st.organ_doses or {}).get('selected_method')} (override: {method or 'none, use default'})")
        return RedirectResponse(f"/studies/{study_id}#organ-dose", status_code=303)

    # ------------------------------------------------------------------ health / keep it internal (v0.9)
    @app.get("/system/health", response_class=HTMLResponse)
    def system_health(request: Request, user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from .. import egress
        from ..health import record, run_checks
        from ..models import SelfTestRun
        from ..summary import month_bounds
        from ..updates import key_id, load_trusted_keys

        checks = run_checks(db)
        record(db, checks, notify=False)
        runs = db.scalars(select(SelfTestRun).order_by(SelfTestRun.id.desc()).limit(10)).all()
        s = get_settings()
        backups = sorted(s.backup_path.glob("dosetrack-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)[:10] \
            if s.backup_path.is_dir() else []
        try:
            keys = [key_id(k) for k in load_trusted_keys()]
            key_err = None
        except Exception as e:
            keys, key_err = [], f"{type(e).__name__}: {e}"
        updates_log = db.scalars(select(AuditLog).where(AuditLog.action.in_(
            ("diagnostic_bundle", "summary_export", "selftest", "backup"))).order_by(AuditLog.id.desc()).limit(20)).all()
        return render(request, "health.html", user, checks=checks, eg=egress.status(), runs=runs, s=s,
                      backups=[(p.name, p.stat().st_size, datetime.fromtimestamp(p.stat().st_mtime)) for p in backups],
                      keys=keys, key_err=key_err, last_month=month_bounds(None)[0].strftime("%Y-%m"),
                      exports=updates_log, msg=request.query_params.get("msg"))

    @app.post("/system/selftest", dependencies=[Depends(check_csrf)])
    def system_selftest(user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..selftest import run_and_record

        run = run_and_record(f"manual:{user.username}")
        audit(db, user, "selftest", run.version, "passed" if run.passed else "FAILED")
        msg = "Self-test passed" if run.passed else "Self-test FAILED: see the steps below"
        return RedirectResponse(f"/system/health?msg={msg}", status_code=303)

    @app.post("/system/diagnostics", dependencies=[Depends(check_csrf)])
    def system_diagnostics(include_network: str = Form(""), rdsr_errors: str = Form(""), studies: str = Form(""),
                           user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        from ..diagnostics import build_bundle

        try:
            ids = [int(x) for x in studies.replace(" ", "").split(",") if x] if studies.strip() else None
        except ValueError:
            raise HTTPException(400, "Study ids must be numbers separated by commas")
        data, man = build_bundle(db, include_network=bool(include_network), rdsr_errors=bool(rdsr_errors),
                                 rdsr_study_ids=ids, requested_by=user.username)
        audit(db, user, "diagnostic_bundle", man["bundle"],
              f"{len(man['files'])} files, {man['counts']['dose_reports']} de-identified dose reports, "
              f"network settings {'included' if include_network else 'hidden'}")
        db.commit()
        return StreamingResponse(iter([data]), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="dosetrack-diagnostics-{man["bundle"]}.zip"'})

    @app.post("/system/summary", dependencies=[Depends(check_csrf)])
    def system_summary(month: str = Form(""), pseudonymize: str = Form(""),
                       user: User = Depends(require("physicist")), db: Session = Depends(get_db)):
        import re as _re

        from ..summary import build_summary

        if month and not _re.fullmatch(r"\d{4}-\d{2}", month):
            raise HTTPException(400, "Month must look like 2026-11")
        data, summ = build_summary(db, month or None, pseudonymize_sites=bool(pseudonymize))
        audit(db, user, "summary_export", summ["month"], "scanners pseudonymised" if pseudonymize else None)
        db.commit()
        return StreamingResponse(iter([data]), media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="dosetrack-summary-{summ["month"]}.zip"'})

    @app.post("/system/backup", dependencies=[Depends(check_csrf)])
    def system_backup(user: User = Depends(require("admin")), db: Session = Depends(get_db)):
        from ..updates import backup_database

        p = backup_database(f"manual-{user.username}")
        audit(db, user, "backup", p.name if p else None)
        msg = f"Backup written: {p.name}" if p else "PostgreSQL: back up with pg_dump"
        return RedirectResponse(f"/system/health?msg={msg}", status_code=303)

    # ------------------------------------------------------------------ users
    @app.get("/users", response_class=HTMLResponse)
    def users(request: Request, new_key: str = "", user: User = Depends(ui_user), db: Session = Depends(get_db)):
        rows = db.scalars(select(User).order_by(User.username)).all() if has_role(user, "admin") else [user]
        return render(request, "users.html", user, rows=rows, roles=ROLES, new_key=new_key)

    @app.post("/users", dependencies=[Depends(check_csrf)])
    def user_create(username: str = Form(...), password: str = Form(...), role: str = Form("viewer"),
                    full_name: str = Form(""), user: User = Depends(require("admin")), db: Session = Depends(get_db)):
        if len(password) < 10:
            raise HTTPException(400, "Password must be at least 10 characters")
        if db.scalar(select(User).where(User.username == username.strip())):
            raise HTTPException(400, "Username exists")
        create_user(db, username.strip(), password, role, full_name.strip() or None)
        audit(db, user, "user_create", username, role)
        return RedirectResponse("/users", status_code=303)

    @app.post("/users/{uid}", dependencies=[Depends(check_csrf)])
    def user_update(request: Request, uid: int, action: str = Form(...), role: str = Form(""), expires: str = Form(""),
                    user: User = Depends(ui_user), db: Session = Depends(get_db)):
        target = db.get(User, uid)
        if not target:
            raise HTTPException(404)
        if action == "apikey":
            if target.id != user.id and not has_role(user, "admin"):
                raise HTTPException(403)
            key = new_api_key(db, target)
            audit(db, user, "api_key_create", target.username)
            return render(request, "users.html", user,
                          rows=db.scalars(select(User).order_by(User.username)).all() if has_role(user, "admin")
                          else [user], roles=ROLES, new_key=key, key_for=target.username)
        if not has_role(user, "admin"):
            raise HTTPException(403)
        if action == "role" and role in ROLES:
            target.role = role
        elif action == "toggle" and target.id != user.id:
            target.active = not target.active
        elif action == "expires":  # v0.17: access end date (consultants); empty = no end date
            d = _parse_date(expires)
            target.access_expires = datetime.combine(d, datetime.max.time()).replace(microsecond=0) if d else None
            role = d.isoformat() if d else "no end date"
        audit(db, user, f"user_{action}", target.username, role or None)
        return RedirectResponse("/users", status_code=303)

    @app.get("/help", response_class=HTMLResponse)
    def help_page(request: Request, user: User = Depends(ui_user)):
        return render(request, "help.html", user, defaults=DEFAULT_RULES, s=get_settings())

    from .workflow import register as _register_workflow

    _register_workflow(app, render, _site_devices)
    from .scannerdata import register as _register_scannerdata

    _register_scannerdata(app, render)
    from .screens import register as _register_screens

    _register_screens(app, render)
    from .consultweb import register as _register_consult

    _register_consult(app, render)
    return app
