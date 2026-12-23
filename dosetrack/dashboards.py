"""Customisable dashboards (v0.11).

Every user has one or more dashboards (tabs). A dashboard is an ordered list of widgets; each widget is a small
JSON spec: {"id", "type", "w" (1-4 of a 4-column grid), "title", "p": {parameters}}. The server computes each
widget's data when the page is drawn, so nothing is cached and no data leaves the page.

Filters cascade: a widget parameter left blank inherits the dashboard's filters (scanners, days), which the
viewer can override for one look with the time-range control at the top of the page without saving anything.

Role defaults: a physicist or admin can make one of their dashboards the starting dashboard for a role. New users
of that role get a copy; anyone can go back to it with "Reset to role default". Built-in presets (CT physicist,
IR physicist, lead physicist, technologist) are always available when adding a dashboard.
"""

from __future__ import annotations

import copy
import logging
import secrets
import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload

from .models import (Alert, Dashboard, Device, FleetSignal, HealthState, ProtocolMapping, StandardProtocol, Study,
                     User)

log = logging.getLogger(__name__)

MAX_WIDGETS = 40
MAX_DASHBOARDS = 20
DAY_CHOICES = [1, 7, 30, 90, 180, 365]

# --------------------------------------------------------------------------------------------- metrics


def _e(s: Study):
    return s.effective_dose_icrp103_msv if s.effective_dose_icrp103_msv is not None else s.effective_dose_msv


def _min(s: Study):
    return s.fluoro_time_s / 60.0 if s.fluoro_time_s is not None else None


# key: (label, unit, modality, getter, decimals)
from .chartbuilder import METRIC_FIELD  # noqa: E402

METRICS = {
    "ctdivol": ("CTDIvol (max)", "mGy", "CT", lambda s: s.ctdivol_max_mgy, 1),
    "dlp": ("DLP (total)", "mGy·cm", "CT", lambda s: s.dlp_total_mgycm, 0),
    "ssde": ("SSDE (max)", "mGy", "CT", lambda s: s.ssde_max_mgy, 1),
    "e": ("Effective dose", "mSv", "CT", _e, 2),
    "noise": ("Global noise", "HU", "CT", lambda s: s.global_noise_hu, 1),
    "diameter": ("Effective diameter", "cm", "CT", lambda s: s.effective_diameter_cm, 1),
    "kap": ("KAP (total)", "Gy·cm²", "XA", lambda s: s.dap_total_gycm2, 1),
    "kar": ("Ka,r (total)", "Gy", "XA", lambda s: s.rp_dose_total_gy, 2),
    "psd": ("Peak skin dose", "Gy", "XA", lambda s: s.psd_gy, 2),
    "fluoro_min": ("Fluoro time", "min", "XA", _min, 1),
    "frames": ("Acquisition frames", "count", "XA", lambda s: s.frames_total, 0),
}

KPI_METRICS = {
    "studies": "Number of studies",
    "open_alerts": "Open alerts",
    "critical_alerts": "Open critical alerts",
    "followups": "Patient follow-ups pending",
    "protocols_to_review": "Protocol names to review",
    "above_drl_pct": "Studies above DRL (%)",
    "median": "Median of a dose metric",
    "p75": "75th percentile of a dose metric",
    "psd_over_3": "Peak skin dose ≥ 3 Gy (count)",
    "kar_over_5": "Ka,r ≥ 5 Gy (count)",
    "drift_open": "Open drift signals",
    "alerts_per_100": "Interrupting alerts per 100 exams (alert load)",
    "cms_fail_pct": "CMS1074 estimate: failing (%)",
    "offcentre": "CT off-centre ≥ 2 cm (%)",
    "awaiting_reason": "Alerts waiting for a tech reason",
}

LINKS = [("/alerts", "Alerts"), ("/studies", "Studies"), ("/patients", "Patients"), ("/analytics", "Analytics"),
         ("/benchmarks", "Benchmarks"), ("/quality", "CT quality"), ("/quality/cms", "CMS1074"),
         ("/fleet", "Fleet"), ("/fleet/drift", "Drift"), ("/utilization", "Utilization"),
         ("/documents", "Letters"), ("/protocols", "Protocols"), ("/protocols/standard", "Protocol reference"),
         ("/rules", "Alert rules"), ("/tech", "My scanners"), ("/tech/prior", "Prior dose check"),
         ("/simulator", "Dose simulator"), ("/system/health", "System health")]

# --------------------------------------------------------------------------------------------- catalogue
# Parameter kinds: modality, devices, days, protocol, metric (dose metric), kpi, int, text, select, links.
# A parameter whose value is "" (or [] for devices) inherits the dashboard filter where one exists.

P_MOD = ("modality", "modality", "Modality")
P_DEV = ("devices", "devices", "Scanners")
P_DAYS = ("days", "days", "Period")
P_PROT = ("protocol", "protocol", "Standard protocol")

WIDGETS: dict[str, dict] = {
    "kpi": dict(label="Number tile", cat="General", w=1,
                desc="One number with the change from the previous period: counts, medians, percentages.",
                params=[("metric", "kpi", "Show"), ("dose_metric", "metric", "Dose metric (for median / 75th)"),
                        P_MOD, P_DEV, P_DAYS, P_PROT]),
    "trend": dict(label="Weekly trend", cat="Charts", w=2,
                  desc="Weekly median (and 25th–75th band) of a dose metric, with the DRL if one is set.",
                  params=[("metric", "metric", "Metric"), P_DEV, P_PROT, ("weeks", "int", "Weeks"),
                          ("split", "select:none=One line|device=One line per scanner", "Lines")]),
    "volume": dict(label="Studies per week", cat="Charts", w=2,
                   desc="Weekly study counts, stacked by modality or by scanner.",
                   params=[P_MOD, P_DEV, ("weeks", "int", "Weeks"),
                           ("split", "select:modality=By modality|device=By scanner", "Stack")]),
    "distribution": dict(label="Distribution", cat="Charts", w=2,
                         desc="Histogram of a dose metric with median, 75th percentile and DRL markers.",
                         params=[("metric", "metric", "Metric"), P_DEV, P_DAYS, P_PROT, ("bins", "int", "Bins")]),
    "scatter": dict(label="Dose vs patient size", cat="CT", w=2,
                    desc="Each CT study as a dot: dose metric against effective diameter.",
                    params=[("metric", "metric", "Metric"), P_DEV, P_DAYS, P_PROT]),
    "protocol_table": dict(label="Protocol medians vs DRL", cat="Tables", w=4,
                           desc="Median and 75th percentile per standard protocol, flagged against your DRLs.",
                           params=[P_MOD, P_DEV, P_DAYS, ("limit", "int", "Rows")]),
    "alerts": dict(label="Alerts list", cat="Tables", w=2,
                   desc="Open alerts, filtered by modality, scanner and minimum severity.",
                   params=[P_MOD, P_DEV, ("min_severity", "select:=Any|notice=Notice or worse|warning=Warning or "
                                          "worse|critical=Critical only", "Severity"), ("limit", "int", "Rows")]),
    "recent": dict(label="Recent studies", cat="Tables", w=4,
                   desc="Most recent studies with their doses.",
                   params=[P_MOD, P_DEV, P_PROT, ("limit", "int", "Rows")]),
    "top_cases": dict(label="Highest-dose cases", cat="Tables", w=2,
                      desc="The top studies by a dose metric in the period.",
                      params=[("metric", "metric", "Metric"), P_DEV, P_DAYS, P_PROT, ("limit", "int", "Rows")]),
    "followups": dict(label="Skin follow-ups due", cat="Fluoro/IR", w=2,
                      desc="Patients whose substantial-radiation-dose alert still needs follow-up.",
                      params=[P_DEV, ("limit", "int", "Rows")]),
    "fleet": dict(label="Fleet outliers", cat="CT", w=2,
                  desc="Scanner × protocol cells above 1.20 or below 0.83 of the fleet median.",
                  params=[P_DAYS, ("limit", "int", "Rows")]),
    "drift": dict(label="Drift signals", cat="Quality", w=2,
                  desc="Open statistical process control signals (weekly medians).",
                  params=[P_DEV, ("limit", "int", "Rows")]),
    "cms": dict(label="CMS1074 estimate", cat="Quality", w=2,
                desc="Failing percentage per CMS1074 category from stored results (internal estimate).",
                params=[P_DEV, P_DAYS]),
    "tech_mine": dict(label="Exams on my scanners", cat="Technologist", w=4,
                      desc="Recent exams on the scanners you picked on My scanners, with alerts and centring.",
                      params=[P_DEV, ("hours", "int", "Hours")]),
    "awaiting": dict(label="Alerts waiting for a reason", cat="Technologist", w=2,
                     desc="Open alerts on recent exams that still need the technologist's reason.",
                     params=[P_DEV, ("limit", "int", "Rows")]),
    "health": dict(label="System health", cat="System", w=1,
                   desc="Health checks that need attention.", params=[]),
    "custom": dict(label="Custom chart (build your own)", cat="Build your own", w=2,
                   desc="Pick any RDSR / DICOM field for x and y, the chart type, statistic, grouping and filters.",
                   params=[]),
    "note": dict(label="Note", cat="General", w=1, desc="Your own text: a reminder, a phone list, a policy.",
                 params=[("text", "text", "Text")]),
    "links": dict(label="Quick links", cat="General", w=1, desc="Shortcuts to the pages you use most.",
                  params=[("links", "links", "Links")]),
}

CATEGORIES = ["Build your own", "General", "Charts", "CT", "Fluoro/IR", "Tables", "Quality", "Technologist", "System"]


def _w(type_: str, w: int | None = None, title: str = "", **p) -> dict:
    return {"id": secrets.token_hex(4), "type": type_, "w": w or WIDGETS[type_]["w"], "title": title, "p": p}


def _presets() -> dict[str, dict]:
    return {
        "lead": dict(name="Overview", label="Lead physicist (everything)", filters={"days": 30}, widgets=[
            _w("kpi", metric="studies"), _w("kpi", metric="open_alerts"), _w("kpi", metric="followups"),
            _w("kpi", metric="protocols_to_review"),
            _w("volume", 4, weeks=26), _w("alerts", 2, limit=10), _w("drift", 1, limit=6), _w("health", 1),
            _w("recent", 4, limit=12)]),
        "ct": dict(name="CT", label="CT physicist", filters={"days": 90}, widgets=[
            _w("kpi", metric="studies", modality="CT", days=7), _w("kpi", metric="above_drl_pct", modality="CT"),
            _w("kpi", metric="median", dose_metric="ctdivol", modality="CT"), _w("kpi", metric="drift_open"),
            _w("trend", 2, metric="ctdivol", weeks=26, split="device", protocol="top:CT"), _w("fleet", 2, limit=10),
            _w("distribution", 2, metric="ssde", bins=20, protocol="top:CT"),
            _w("scatter", 2, metric="ctdivol", protocol="top:CT"),
            _w("protocol_table", 4, modality="CT", limit=15),
            _w("alerts", 2, modality="CT", limit=8), _w("cms", 2)]),
        "ir": dict(name="Fluoro / IR", label="IR / fluoroscopy physicist", filters={"days": 90}, widgets=[
            _w("kpi", metric="studies", modality="XA", days=7), _w("kpi", metric="psd_over_3", days=30),
            _w("kpi", metric="followups"), _w("kpi", metric="median", dose_metric="kap", modality="XA"),
            _w("top_cases", 2, metric="psd", limit=10), _w("followups", 2, limit=10),
            _w("trend", 2, metric="kap", weeks=26, split="device"), _w("distribution", 2, metric="kar", bins=20),
            _w("protocol_table", 4, modality="XA", limit=15), _w("alerts", 4, modality="XA", limit=10)]),
        "tech": dict(name="My shift", label="Technologist", filters={"days": 7}, widgets=[
            _w("kpi", metric="studies", days=1), _w("kpi", metric="awaiting_reason"),
            _w("kpi", metric="offcentre", modality="CT", days=7), _w("links", 1, links=["/tech/prior", "/tech",
                                                                                       "/protocols/standard"]),
            _w("tech_mine", 4, hours=24), _w("awaiting", 2, limit=10),
            _w("note", 2, text="Centre the patient at isocentre: an off-centre patient gets more dose with tube "
                               "current modulation.")]),
        "blank": dict(name="New dashboard", label="Blank", filters={"days": 30}, widgets=[]),
    }


PRESET_FOR_ROLE = {"admin": "lead", "consultant": "lead", "physicist": "lead", "technologist": "tech", "viewer": "lead"}


def preset(key: str, db: Session | None = None) -> dict:
    """A preset's layout. Widgets asking for protocol "top:<modality>" get this site's busiest standard protocol,
    so a new CT dashboard opens on real data rather than a mix of head and body exams."""
    p = copy.deepcopy(_presets().get(key) or _presets()["blank"])
    for w in p["widgets"]:
        v = w["p"].get("protocol")
        if isinstance(v, str) and v.startswith("top:"):
            top = busiest_protocol(db, v[4:]) if db is not None else None
            if top:
                w["p"]["protocol"] = top
            else:
                w["p"].pop("protocol")
    return p


def busiest_protocol(db: Session, modality: str, days: int = 365) -> int | None:
    since = datetime.now() - timedelta(days=days)
    row = db.execute(select(ProtocolMapping.standard_protocol_id, func.count(Study.id))
                     .join(Study, Study.protocol_mapping_id == ProtocolMapping.id)
                     .where(ProtocolMapping.status.in_(("approved", "auto")), Study.modality == modality,
                            Study.study_datetime >= since, ProtocolMapping.standard_protocol_id.is_not(None))
                     .group_by(ProtocolMapping.standard_protocol_id).order_by(func.count(Study.id).desc())).first()
    return row[0] if row else None


def preset_choices() -> list[tuple[str, str]]:
    return [(k, v["label"]) for k, v in _presets().items()]


# --------------------------------------------------------------------------------------------- validation


def _int(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def clean_widget(w: dict) -> dict | None:
    """Validate one widget spec from the browser; unknown types are dropped, values clamped."""
    if not isinstance(w, dict) or w.get("type") not in WIDGETS:
        return None
    t = w["type"]
    out = {"id": str(w.get("id") or secrets.token_hex(4))[:16], "type": t, "w": _int(w.get("w"), 1, 4, WIDGETS[t]["w"]),
           "title": str(w.get("title") or "")[:80], "p": {}}
    p = w.get("p") if isinstance(w.get("p"), dict) else {}
    if t == "custom":
        from .chartbuilder import clean_spec

        out["p"]["spec"] = clean_spec(p.get("spec"))
        return out
    for name, kind, _label in WIDGETS[t]["params"]:
        v = p.get(name)
        if v in (None, "", []):
            continue
        if kind == "modality":
            if v in ("CT", "XA", "DX"):
                out["p"][name] = v
        elif kind == "devices":
            ids = sorted({int(x) for x in (v if isinstance(v, list) else [v]) if str(x).isdigit()})[:50]
            if ids:
                out["p"][name] = ids
        elif kind == "days":
            out["p"][name] = _int(v, 1, 3650, 30)
        elif kind == "protocol":
            if str(v).isdigit():
                out["p"][name] = int(v)
        elif kind == "metric":
            if v in METRICS:
                out["p"][name] = v
        elif kind == "kpi":
            if v in KPI_METRICS:
                out["p"][name] = v
        elif kind == "int":
            out["p"][name] = _int(v, 1, 520, 10)
        elif kind == "text":
            out["p"][name] = str(v)[:2000]
        elif kind.startswith("select:"):
            if str(v) in [o.split("=")[0] for o in kind[7:].split("|")]:
                out["p"][name] = str(v)
        elif kind == "links":
            ok = {h for h, _ in LINKS}
            out["p"][name] = [h for h in (v if isinstance(v, list) else [v]) if h in ok][:12]
    return out


def clean_filters(f: dict | None) -> dict:
    f = f if isinstance(f, dict) else {}
    out = {"days": _int(f.get("days"), 1, 3650, 30)}
    ids = sorted({int(x) for x in (f.get("devices") or []) if str(x).isdigit()})[:50]
    if ids:
        out["devices"] = ids
    return out


def clean_layout(widgets) -> list[dict]:
    out = [c for c in (clean_widget(w) for w in (widgets if isinstance(widgets, list) else [])) if c]
    seen = set()
    for w in out:  # ids must be unique within a dashboard
        while w["id"] in seen:
            w["id"] = secrets.token_hex(4)
        seen.add(w["id"])
    return out[:MAX_WIDGETS]


# --------------------------------------------------------------------------------------------- dashboards CRUD


def user_dashboards(db: Session, user: User) -> list[Dashboard]:
    ds = db.scalars(select(Dashboard).where(Dashboard.user_id == user.id).order_by(Dashboard.position,
                                                                                    Dashboard.id)).all()
    if not ds:
        ds = [create_from_role_default(db, user)]
    return ds


def role_default(db: Session, role: str) -> Dashboard | None:
    return db.scalar(select(Dashboard).where(Dashboard.role_default == role).order_by(Dashboard.updated_at.desc()))


def create_from_role_default(db: Session, user: User, position: int = 0) -> Dashboard:
    src = role_default(db, user.role)
    if src is not None:
        d = Dashboard(user_id=user.id, name=src.name, position=position, widgets=clean_layout(src.widgets),
                      filters=clean_filters(src.filters))
    else:
        p = preset(PRESET_FOR_ROLE.get(user.role, "lead"), db)
        d = Dashboard(user_id=user.id, name=p["name"], position=position, widgets=p["widgets"],
                      filters=p["filters"])
    db.add(d)
    db.flush()
    return d


def create(db: Session, user: User, source: str, name: str = "") -> Dashboard:
    """source: preset:<key> | copy:<dashboard id> | role."""
    pos = (db.scalar(select(func.max(Dashboard.position)).where(Dashboard.user_id == user.id)) or 0) + 1
    if source == "role":
        d = create_from_role_default(db, user, pos)
    elif source.startswith("copy:") and source[5:].isdigit():
        src = db.get(Dashboard, int(source[5:]))
        if src is None or not can_view(src, user):
            raise PermissionError("dashboard not available")
        d = Dashboard(user_id=user.id, name=src.name, position=pos, widgets=clean_layout(src.widgets),
                      filters=clean_filters(src.filters))
        db.add(d)
    else:
        p = preset(source.split(":", 1)[-1], db)
        d = Dashboard(user_id=user.id, name=p["name"], position=pos, widgets=p["widgets"], filters=p["filters"])
        db.add(d)
    if name.strip():
        d.name = name.strip()[:60]
    db.flush()
    return d


def can_view(d: Dashboard, user: User) -> bool:
    return d.user_id == user.id or d.shared or (d.role_default is not None)


def shared_dashboards(db: Session, user: User) -> list[Dashboard]:
    return db.scalars(select(Dashboard).options(joinedload(Dashboard.user)).where(
        Dashboard.shared.is_(True), Dashboard.user_id != user.id).order_by(Dashboard.name)).all()


# --------------------------------------------------------------------------------------------- data


class Ctx:
    """Per-request context shared by the widgets on one page (a cache, so ten tiles don't each re-query)."""

    def __init__(self, db: Session, user: User, filters: dict, override_days: int | None = None):
        self.db, self.user = db, user
        self.filters = filters or {}
        self.override_days = override_days
        self._cache: dict = {}
        self.now = datetime.now()

    def days(self, p: dict) -> int:
        if p.get("days"):
            return int(p["days"])
        return int(self.override_days or self.filters.get("days") or 30)

    def devices(self, p: dict) -> list[int]:
        return list(p.get("devices") or self.filters.get("devices") or [])

    def studies(self, *, modality=None, devices=(), since=None, until=None, protocol=None) -> list[Study]:
        key = ("st", modality, tuple(devices), since, until, protocol)
        if key not in self._cache:
            q = select(Study).options(joinedload(Study.device),
                                      joinedload(Study.protocol_mapping).joinedload(ProtocolMapping.standard_protocol))
            if modality:
                q = q.where(Study.modality == modality)
            if devices:
                q = q.where(Study.device_id.in_(list(devices)))
            if since:
                q = q.where(Study.study_datetime >= since)
            if until:
                q = q.where(Study.study_datetime < until)
            if protocol:
                q = q.where(Study.protocol_mapping_id.in_(select(ProtocolMapping.id).where(
                    ProtocolMapping.standard_protocol_id == int(protocol),
                    ProtocolMapping.status.in_(("approved", "auto")))))
            rows = self.db.scalars(q.order_by(Study.study_datetime.desc()).limit(50000)).unique().all()
            self._cache[key] = [s for s in rows if not (s.protocol_mapping is not None
                                                       and s.protocol_mapping.status == "ignored")]
        return self._cache[key]

    def device_labels(self) -> dict[int, str]:
        if "dev" not in self._cache:
            self._cache["dev"] = {d.id: d.label for d in self.db.scalars(select(Device))}
        return self._cache["dev"]


def _pct(vals, q):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    k = (len(vals) - 1) * q
    f = int(k)
    c = min(f + 1, len(vals) - 1)
    return vals[f] + (vals[c] - vals[f]) * (k - f)


def _drl(sp: StandardProtocol | None, metric: str):
    if sp is None:
        return None
    return {"ctdivol": sp.drl_ctdivol_mgy, "dlp": sp.drl_dlp_mgycm, "kar": sp.drl_kar_gy,
            "kap": sp.drl_kap_gycm2}.get(metric)


def _metric_mod(metric: str, p: dict) -> str | None:
    return METRICS[metric][2] if metric in METRICS else p.get("modality")


def _title_bits(ctx: Ctx, p: dict, days: bool = True) -> str:
    bits = []
    if p.get("modality"):
        bits.append({"XA": "Fluoro/IR", "CT": "CT", "DX": "DX"}[p["modality"]])
    devs = ctx.devices(p)
    if devs:
        labels = ctx.device_labels()
        bits.append(", ".join(labels.get(i, f"#{i}") for i in devs[:3]) + (f" +{len(devs) - 3}" if len(devs) > 3 else ""))
    if p.get("protocol"):
        sp = ctx.db.get(StandardProtocol, p["protocol"])
        if sp:
            bits.append(sp.name)
    if days:
        bits.append(f"last {ctx.days(p)} d")
    return " · ".join(bits)


def kpi_value(ctx: Ctx, p: dict, since: datetime, until: datetime | None):
    m = p.get("metric") or "studies"
    db = ctx.db
    devs = ctx.devices(p)
    if m in ("studies", "median", "p75", "psd_over_3", "kar_over_5", "above_drl_pct", "offcentre"):
        mod = p.get("modality")
        if m in ("psd_over_3", "kar_over_5"):
            mod = "XA"
        if m == "offcentre":
            mod = "CT"
        if m in ("median", "p75"):
            mod = _metric_mod(p.get("dose_metric") or "ctdivol", p)
        ss = ctx.studies(modality=mod, devices=devs, since=since, until=until, protocol=p.get("protocol"))
        if m == "studies":
            return len(ss)
        if m in ("median", "p75"):
            g = METRICS[p.get("dose_metric") or "ctdivol"][3]
            return _pct([g(s) for s in ss], .5 if m == "median" else .75)
        if m == "psd_over_3":
            return sum(1 for s in ss if (s.psd_gy or 0) >= 3)
        if m == "kar_over_5":
            return sum(1 for s in ss if (s.rp_dose_total_gy or 0) >= 5)
        if m == "offcentre":
            vals = [s for s in ss if s.centering and s.centering.get("radial_cm") is not None]
            if not vals:
                return None
            off = sum(1 for s in vals if s.centering["radial_cm"] >= 2)
            return off / len(vals) * 100
        if m == "above_drl_pct":
            n = above = 0
            for s in ss:
                sp = s.standard_protocol
                if sp is None:
                    continue
                if s.modality == "CT" and sp.drl_ctdivol_mgy and s.ctdivol_max_mgy is not None:
                    n += 1
                    above += s.ctdivol_max_mgy > sp.drl_ctdivol_mgy
                elif s.modality == "XA" and sp.drl_kap_gycm2 and s.dap_total_gycm2 is not None:
                    n += 1
                    above += s.dap_total_gycm2 > sp.drl_kap_gycm2
            return (above / n * 100) if n else None
    if m == "alerts_per_100":
        qs = select(func.count()).select_from(Study).where(Study.study_datetime >= since)
        qa = (select(func.count()).select_from(Alert).join(Study, Study.id == Alert.study_id)
              .where(Study.study_datetime >= since, Alert.group_id.is_(None), Alert.severity.in_(("warning", "critical"))))
        if until is not None:
            qs, qa = qs.where(Study.study_datetime < until), qa.where(Study.study_datetime < until)
        if p.get("modality"):
            qs, qa = qs.where(Study.modality == p["modality"]), qa.where(Study.modality == p["modality"])
        if devs:
            qs, qa = qs.where(Study.device_id.in_(devs)), qa.where(Study.device_id.in_(devs))
        n_ex = db.scalar(qs) or 0
        return (db.scalar(qa) or 0) / n_ex * 100 if n_ex else None
    if until is not None:  # the remaining KPIs are current state, with no "previous period"
        return None
    if m in ("open_alerts", "critical_alerts", "followups", "awaiting_reason"):
        q = select(func.count()).select_from(Alert).join(Study, Study.id == Alert.study_id)
        if m == "followups":
            q = q.where(Alert.requires_followup.is_(True), Alert.followup_completed.is_(False),
                        Alert.status != "resolved")
        else:
            q = q.where(Alert.status == "open")
        if m == "critical_alerts":
            q = q.where(Alert.severity == "critical")
        if m == "awaiting_reason":
            q = q.where(Alert.reason_code.is_(None), Study.study_datetime >= ctx.now - timedelta(days=7))
            devs = devs or [int(i) for i in (ctx.user.home_device_ids or [])]
        if p.get("modality"):
            q = q.where(Study.modality == p["modality"])
        if devs:
            q = q.where(Study.device_id.in_(devs))
        return db.scalar(q) or 0
    if m == "protocols_to_review":
        return db.scalar(select(func.count()).select_from(ProtocolMapping).where(
            ProtocolMapping.status.in_(("unmapped", "suggested")))) or 0
    if m == "drift_open":
        q = select(func.count()).select_from(FleetSignal).where(FleetSignal.status == "open")
        if devs:
            q = q.where(FleetSignal.device_id.in_(devs))
        return db.scalar(q) or 0
    if m == "cms_fail_pct":
        ss = [s for s in ctx.studies(modality="CT", devices=devs, since=since) if s.cms_status in ("pass", "fail")]
        return (sum(s.cms_status == "fail" for s in ss) / len(ss) * 100) if ss else None
    return None


def w_kpi(ctx: Ctx, p: dict) -> dict:
    m = p.get("metric") or "studies"
    days = ctx.days(p)
    since = ctx.now - timedelta(days=days)
    val = kpi_value(ctx, p, since, None)
    prev = kpi_value(ctx, p, since - timedelta(days=days), since)
    unit, dec = "", 0
    label = KPI_METRICS.get(m, m)
    if m in ("median", "p75"):
        dm = METRICS[p.get("dose_metric") or "ctdivol"]
        label = f"{'Median' if m == 'median' else '75th percentile'} {dm[0]}"
        unit, dec = dm[1], dm[4]
    if m.endswith("_pct") or m == "offcentre":
        unit, dec = "%", 1
    if m == "alerts_per_100":
        unit, dec = "per 100 exams", 2
    link = {"open_alerts": "/alerts", "critical_alerts": "/alerts", "followups": "/alerts?status=&followup=1",
            "protocols_to_review": "/protocols", "drift_open": "/fleet/drift", "cms_fail_pct": "/quality/cms",
            "awaiting_reason": "/tech", "studies": "/studies",
            "alerts_per_100": "/alerts/fatigue"}.get(m)
    change = None
    if val is not None and prev not in (None, 0):
        change = (val - prev) / prev * 100
    return dict(label=label, value=val, prev=prev, unit=unit, dec=dec, change=change, link=link,
                sub=_title_bits(ctx, p, days=m not in ("open_alerts", "critical_alerts", "followups",
                                                       "protocols_to_review", "drift_open", "awaiting_reason")),
                higher_is_bad=m not in ("studies",))


def _week0(d: datetime) -> datetime:
    d = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return d - timedelta(days=d.weekday())


def w_trend(ctx: Ctx, p: dict) -> dict:
    metric = p.get("metric") or "ctdivol"
    label, unit, mod, g, dec = METRICS[metric]
    weeks = int(p.get("weeks") or 26)
    start = _week0(ctx.now - timedelta(weeks=weeks - 1))
    ss = ctx.studies(modality=mod, devices=ctx.devices(p), since=start, protocol=p.get("protocol"))
    labels = [(start + timedelta(weeks=i)).strftime("%d %b") for i in range(weeks)]
    groups: dict[str, list[list[float]]] = defaultdict(lambda: [[] for _ in range(weeks)])
    dev_ids: dict[str, int] = {}
    for s in ss:
        v = g(s)
        i = (s.study_datetime - start).days // 7
        if v is None or not 0 <= i < weeks:
            continue
        key = s.device.label if p.get("split") == "device" else "All"
        groups[key][i].append(v)
        dev_ids[key] = s.device_id
    series = []
    for k in sorted(groups):
        series.append({"label": k, "median": [round(_pct(b, .5), 3) if b else None for b in groups[k]],
                       "p25": [round(_pct(b, .25), 3) if len(b) >= 3 else None for b in groups[k]],
                       "p75": [round(_pct(b, .75), 3) if len(b) >= 3 else None for b in groups[k]],
                       "n": [len(b) for b in groups[k]],
                       "dev": dev_ids.get(k) if p.get("split") == "device" else None})
    sp = ctx.db.get(StandardProtocol, p["protocol"]) if p.get("protocol") else None
    return dict(labels=labels, series=series[:8], unit=unit, metric=label, drl=_drl(sp, metric),
                sub=_title_bits(ctx, p, days=False) + (" · " if _title_bits(ctx, p, days=False) else "")
                + f"last {weeks} weeks", n=len(ss),
                drill=dict(start=start.strftime("%Y-%m-%d"), modality=mod, protocol=p.get("protocol") or "",
                           devices=ctx.devices(p), field=METRIC_FIELD.get(metric)))


def w_volume(ctx: Ctx, p: dict) -> dict:
    weeks = int(p.get("weeks") or 26)
    start = _week0(ctx.now - timedelta(weeks=weeks - 1))
    ss = ctx.studies(modality=p.get("modality"), devices=ctx.devices(p), since=start)
    series: dict[str, list[int]] = defaultdict(lambda: [0] * weeks)
    keys: dict = {}
    for s in ss:
        i = (s.study_datetime - start).days // 7
        if 0 <= i < weeks:
            k = s.device.label if p.get("split") == "device" else s.modality
            series[k][i] += 1
            keys[k] = s.device_id if p.get("split") == "device" else s.modality
    return dict(labels=[(start + timedelta(weeks=i)).strftime("%d %b") for i in range(weeks)],
                series=[{"label": k, "data": v, "key": keys.get(k)} for k, v in sorted(series.items())],
                split=p.get("split") or "modality",
                drill=dict(start=start.strftime("%Y-%m-%d"), modality=p.get("modality") or "", devices=ctx.devices(p)),
                sub=_title_bits(ctx, p, days=False) or "All scanners")


def w_distribution(ctx: Ctx, p: dict) -> dict:
    metric = p.get("metric") or "ctdivol"
    label, unit, mod, g, dec = METRICS[metric]
    ss = ctx.studies(modality=mod, devices=ctx.devices(p), since=ctx.now - timedelta(days=ctx.days(p)),
                     protocol=p.get("protocol"))
    vals = sorted(v for v in (g(s) for s in ss) if v is not None)
    bins = int(p.get("bins") or 20)
    sp = ctx.db.get(StandardProtocol, p["protocol"]) if p.get("protocol") else None
    out = dict(metric=label, unit=unit, n=len(vals), sub=_title_bits(ctx, p), drl=_drl(sp, metric),
               median=_pct(vals, .5), p75=_pct(vals, .75), labels=[], counts=[])
    if len(vals) >= 2:
        hi = _pct(vals, .99) or vals[-1]
        lo = vals[0]
        step = (hi - lo) / bins if hi > lo else 1
        counts = [0] * bins
        for v in vals:
            counts[min(bins - 1, int((v - lo) / step))] += 1
        out["labels"] = [round(lo + step * (i + .5), dec + 1) for i in range(bins)]
        out["counts"] = counts
        out["lo"], out["step"] = lo, step
    out["drill"] = dict(modality=mod, protocol=p.get("protocol") or "", devices=ctx.devices(p), days=ctx.days(p),
                        field=METRIC_FIELD.get(metric))
    return out


def w_scatter(ctx: Ctx, p: dict) -> dict:
    metric = p.get("metric") or "ctdivol"
    label, unit, mod, g, dec = METRICS[metric]
    ss = ctx.studies(modality="CT", devices=ctx.devices(p), since=ctx.now - timedelta(days=ctx.days(p)),
                     protocol=p.get("protocol"))
    pts = [{"x": round(s.effective_diameter_cm, 1), "y": round(g(s), 2), "id": s.id} for s in ss
           if s.effective_diameter_cm and g(s) is not None][:3000]
    return dict(points=pts, metric=label, unit=unit, sub=_title_bits(ctx, p), n=len(pts))


def w_protocol_table(ctx: Ctx, p: dict) -> dict:
    from .queries import protocol_stats

    mod = p.get("modality") or "CT"
    devs = ctx.devices(p)
    since = (ctx.now - timedelta(days=ctx.days(p))).date()
    rows = []
    for dev in (devs or [None]):
        rows.extend(protocol_stats(ctx.db, mod, date_from=since, device_id=dev))
    if len(devs) > 1:  # merge per-scanner runs by protocol (sum n, keep the busiest scanner's medians)
        merged: dict = {}
        for r in rows:
            m = merged.get(r["protocol_id"])
            if m is None or r["n"] > m["n"]:
                merged[r["protocol_id"]] = dict(r, n=r["n"] + (m["n"] if m else 0))
            else:
                m["n"] += r["n"]
        rows = sorted(merged.values(), key=lambda r: -r["n"])
    return dict(rows=rows[:int(p.get("limit") or 15)], modality=mod, sub=_title_bits(ctx, p))


SEV_ORDER = ["notice", "warning", "critical"]


def w_alerts(ctx: Ctx, p: dict) -> dict:
    q = (select(Alert).join(Study, Study.id == Alert.study_id)
         .options(joinedload(Alert.study), joinedload(Alert.patient)).where(Alert.status == "open"))
    if p.get("modality"):
        q = q.where(Study.modality == p["modality"])
    devs = ctx.devices(p)
    if devs:
        q = q.where(Study.device_id.in_(devs))
    if p.get("min_severity") in SEV_ORDER:
        q = q.where(Alert.severity.in_(SEV_ORDER[SEV_ORDER.index(p["min_severity"]):]))
    rows = ctx.db.scalars(q.order_by(Alert.created_at.desc()).limit(500)).unique().all()
    rank = {s: i for i, s in enumerate(SEV_ORDER)}
    rows = sorted(rows, key=lambda a: (-rank.get(a.severity, -1), -a.id))
    return dict(rows=rows[:int(p.get("limit") or 10)], total=len(rows), sub=_title_bits(ctx, p, days=False))


def w_recent(ctx: Ctx, p: dict) -> dict:
    from .queries import study_query

    devs = ctx.devices(p)
    q = study_query(ctx.db, modality=p.get("modality"), standard_protocol_id=p.get("protocol"))
    if devs:
        q = q.where(Study.device_id.in_(devs))
    return dict(rows=ctx.db.scalars(q.limit(int(p.get("limit") or 12))).unique().all(),
                sub=_title_bits(ctx, p, days=False))


def w_top_cases(ctx: Ctx, p: dict) -> dict:
    metric = p.get("metric") or "psd"
    label, unit, mod, g, dec = METRICS[metric]
    ss = ctx.studies(modality=mod, devices=ctx.devices(p), since=ctx.now - timedelta(days=ctx.days(p)),
                     protocol=p.get("protocol"))
    top = sorted((s for s in ss if g(s) is not None), key=lambda s: -g(s))[:int(p.get("limit") or 10)]
    return dict(rows=[(s, g(s)) for s in top], metric=label, unit=unit, dec=dec, sub=_title_bits(ctx, p))


def w_followups(ctx: Ctx, p: dict) -> dict:
    q = (select(Alert).join(Study, Study.id == Alert.study_id).options(joinedload(Alert.study), joinedload(Alert.patient))
         .where(Alert.requires_followup.is_(True), Alert.followup_completed.is_(False), Alert.status != "resolved"))
    devs = ctx.devices(p)
    if devs:
        q = q.where(Study.device_id.in_(devs))
    rows = ctx.db.scalars(q.order_by(Alert.created_at).limit(int(p.get("limit") or 10))).unique().all()
    return dict(rows=rows, sub=_title_bits(ctx, p, days=False), now=ctx.now)


def w_fleet(ctx: Ctx, p: dict) -> dict:
    from .fleet import fleet_grid

    g = fleet_grid(ctx.db, days=ctx.days(p))
    devs = {d.id: d.label for d in g["devices"]}
    flags = []
    for r in g["rows"]:
        for c in r["cells"]:
            if c["flag"]:
                flags.append(dict(protocol=r["sp"].name, device=devs.get(c["device_id"], "?"), ratio=c["ratio"],
                                  median=c["median"], n=c["n"], flag=c["flag"]))
    flags.sort(key=lambda f: -abs((f["ratio"] or 1) - 1))
    return dict(rows=flags[:int(p.get("limit") or 10)], total=len(flags), unit=g["metric"].unit
                if hasattr(g["metric"], "unit") else "", sub=f"last {ctx.days(p)} d")


def w_drift(ctx: Ctx, p: dict) -> dict:
    q = (select(FleetSignal).options(joinedload(FleetSignal.device), joinedload(FleetSignal.standard_protocol))
         .where(FleetSignal.status == "open"))
    devs = ctx.devices(p)
    if devs:
        q = q.where(FleetSignal.device_id.in_(devs))
    rows = ctx.db.scalars(q.order_by(FleetSignal.week_start.desc()).limit(int(p.get("limit") or 10))).all()
    return dict(rows=rows, sub=_title_bits(ctx, p, days=False))


def w_cms(ctx: Ctx, p: dict) -> dict:
    from .ecqm import CATEGORIES as CMS

    ss = [s for s in ctx.studies(modality="CT", devices=ctx.devices(p), since=ctx.now - timedelta(days=ctx.days(p)))
          if s.cms_status in ("pass", "fail") and s.cms_category in CMS]
    by: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for s in ss:
        by[s.cms_category][0] += 1
        by[s.cms_category][1] += s.cms_status == "fail"
    rows = [dict(name=CMS[k].name, den=v[0], num=v[1], rate=v[1] / v[0] * 100) for k, v in by.items()]
    rows.sort(key=lambda r: -r["rate"])
    den = sum(r["den"] for r in rows)
    return dict(rows=rows, den=den, rate=(sum(r["num"] for r in rows) / den * 100) if den else None,
                sub=_title_bits(ctx, p))


def w_tech_mine(ctx: Ctx, p: dict) -> dict:
    from . import tech

    devs = ctx.devices(p) or [int(i) for i in (ctx.user.home_device_ids or [])]
    rows = tech.recent_studies(ctx.db, devs or None, int(p.get("hours") or 24))
    labels = ctx.device_labels()
    return dict(rows=rows[:200], sub=(", ".join(labels.get(i, "?") for i in devs) if devs else "All scanners")
                + f" · last {int(p.get('hours') or 24)} h")


def w_awaiting(ctx: Ctx, p: dict) -> dict:
    from . import tech

    devs = ctx.devices(p) or [int(i) for i in (ctx.user.home_device_ids or [])]
    rows = tech.awaiting_reason(ctx.db, devs or None)
    return dict(rows=rows[:int(p.get("limit") or 10)], total=len(rows))


def w_health(ctx: Ctx, p: dict) -> dict:
    rows = ctx.db.scalars(select(HealthState).order_by(HealthState.name)).all()
    return dict(rows=rows, bad=[r for r in rows if r.status in ("warn", "fail")])


def w_custom(ctx: Ctx, p: dict) -> dict:
    from .chartbuilder import compute as cb

    d = cb(ctx.db, p.get("spec") or {}, ctx.days({}), ctx.devices({}))
    d["sub"] = f"{d.get('n', 0):,} {'events' if d.get('level') == 'event' else 'studies'} · last {d.get('days', ctx.days({}))} d" \
        if "need" not in d else ""
    return d


def w_note(ctx: Ctx, p: dict) -> dict:
    return dict(text=p.get("text") or "")


def w_links(ctx: Ctx, p: dict) -> dict:
    lab = dict(LINKS)
    return dict(links=[(h, lab[h]) for h in (p.get("links") or []) if h in lab])


COMPUTE = {k: globals()[f"w_{k}"] for k in WIDGETS}


def compute(ctx: Ctx, w: dict) -> dict:
    try:
        return {"ok": True, "data": COMPUTE[w["type"]](ctx, w.get("p") or {})}
    except Exception as exc:  # one broken widget must not take the dashboard down
        log.exception("dashboard widget %s failed", w.get("type"))
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}


def options(db: Session) -> dict:
    """Choices for the widget settings form (scanners, protocols, metrics...)."""
    devices = db.scalars(select(Device).order_by(Device.category, Device.id)).all()
    protos = db.scalars(select(StandardProtocol).order_by(StandardProtocol.modality, StandardProtocol.name)).all()
    return {
        "devices": [{"id": d.id, "label": d.label, "cat": d.category} for d in devices],
        "protocols": [{"id": s.id, "label": s.name, "mod": s.modality} for s in protos],
        "metrics": [{"key": k, "label": f"{v[0]} ({v[2] if v[2] != 'XA' else 'Fluoro/IR'})", "mod": v[2]}
                    for k, v in METRICS.items()],
        "kpis": [{"key": k, "label": v} for k, v in KPI_METRICS.items()],
        "links": [{"href": h, "label": lab} for h, lab in LINKS],
        "days": DAY_CHOICES,
        "widgets": {k: {"label": v["label"], "cat": v["cat"], "w": v["w"], "desc": v["desc"],
                        "params": [{"name": n, "kind": kd, "label": lb} for n, kd, lb in v["params"]]}
                    for k, v in WIDGETS.items()},
        "categories": CATEGORIES,
        "builder": __import__("dosetrack.chartbuilder", fromlist=["field_options"]).field_options(db),
    }


def median(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None
