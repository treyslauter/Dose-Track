"""v0.11: customisable dashboards (per-user tabs, widget library, presets, role defaults, export/import)."""

import json
import re

from tests.test_v07 import _login, _tech_setup


def _csrf(c, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def _layout(c, did):
    html = c.get(f"/?d={did}").text
    return json.loads(re.search(r'<script type="application/json" id="dash-layout">(.*?)</script>', html, re.S).group(1))


def test_presets_render_every_widget(db, tmp_path):
    from dosetrack import dashboards as dash

    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/")
    assert r.status_code == 200 and "Overview" in r.text  # physicists start on the lead preset
    tok = _csrf(c)
    for key, _ in dash.preset_choices():
        r = c.post("/dashboards/new", data={"csrf": tok, "source": f"preset:{key}"}, follow_redirects=True)
        assert r.status_code == 200
        assert "could not be drawn" not in r.text, key
    # a dashboard with one of every widget type also renders without errors
    every = [{"type": t, "p": {}} for t in dash.WIDGETS]
    with db.session_scope() as s:
        from dosetrack.models import Dashboard, User
        from sqlalchemy import select
        u = s.scalar(select(User).where(User.username == "phys"))
        d = Dashboard(user_id=u.id, name="All", widgets=dash.clean_layout(every), filters={"days": 30})
        s.add(d)
        s.flush()
        did = d.id
    r = c.get(f"/?d={did}")
    assert r.status_code == 200 and "could not be drawn" not in r.text
    assert len(_layout(c, did)["widgets"]) == len(dash.WIDGETS)


def test_save_validates_and_persists_order(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    tok = _csrf(c)
    r = c.post("/dashboards/new", data={"csrf": tok, "source": "preset:blank", "name": "Cath lab"}, follow_redirects=False)
    did = int(re.search(r"d=(\d+)", r.headers["location"]).group(1))
    layout = {"name": "Cath lab", "filters": {"days": 90, "devices": ["1", "x"]}, "widgets": [
        {"id": "a", "type": "top_cases", "w": 9, "p": {"metric": "psd", "limit": 5, "evil": "<script>"}},
        {"id": "a", "type": "kpi", "w": 1, "title": "<b>PSD</b>", "p": {"metric": "psd_over_3", "days": "30"}},
        {"type": "not_a_widget"}]}
    r = c.post(f"/dashboards/{did}/save", data={"csrf": tok, "layout": json.dumps(layout)}, follow_redirects=True)
    assert r.status_code == 200 and "Dashboard saved" in r.text
    saved = _layout(c, did)
    assert [w["type"] for w in saved["widgets"]] == ["top_cases", "kpi"]
    assert saved["widgets"][0]["w"] == 4 and "evil" not in saved["widgets"][0]["p"]
    assert saved["widgets"][0]["id"] != saved["widgets"][1]["id"]
    assert saved["filters"] == {"days": 90, "devices": [1]}
    assert "<b>PSD</b>" not in r.text and "&lt;b&gt;PSD&lt;/b&gt;" in r.text  # titles are escaped


def test_other_users_cannot_edit_and_sharing_and_role_default(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    tok = _csrf(c)
    r = c.post("/dashboards/new", data={"csrf": tok, "source": "preset:ct"}, follow_redirects=False)
    did = int(re.search(r"d=(\d+)", r.headers["location"]).group(1))
    # make the CT dashboard the default for technologists
    c.post(f"/dashboards/{did}/action", data={"csrf": tok, "action": "make_default", "role": "technologist"})
    c.post(f"/dashboards/{did}/action", data={"csrf": tok, "action": "share"})

    from fastapi.testclient import TestClient
    from dosetrack.web.app import create_app
    t = TestClient(create_app())
    _login(t, "tech", "technologist-pw-1")
    home = t.get("/")
    assert home.status_code == 200 and "<h1>CT</h1>" in home.text  # new tech user got the role default
    ttok = _csrf(t)
    # cannot save, rename or set role defaults on someone else's dashboard
    assert t.post(f"/dashboards/{did}/save", data={"csrf": ttok, "layout": "{}"}).status_code == 404
    assert t.get(f"/?d={did}").status_code == 200  # shared: viewable
    own = int(re.search(r'href="/\?d=(\d+)" class="on"', home.text).group(1))
    assert t.post(f"/dashboards/{own}/action", data={"csrf": ttok, "action": "make_default",
                                                     "role": "viewer"}).status_code == 403
    # copy the shared dashboard
    r = t.post("/dashboards/new", data={"csrf": ttok, "source": f"copy:{did}"}, follow_redirects=True)
    assert r.status_code == 200 and r.text.count('class="on"') >= 1


def test_export_import_between_sites(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    tok = _csrf(c)
    r = c.post("/dashboards/new", data={"csrf": tok, "source": "preset:ir"}, follow_redirects=False)
    did = int(re.search(r"d=(\d+)", r.headers["location"]).group(1))
    exp = c.get(f"/dashboards/{did}/export")
    assert exp.status_code == 200 and "attachment" in exp.headers["content-disposition"]
    data = exp.json()
    assert data["dosetrack_dashboard"] == 1 and data["widgets"]
    data["widgets"][0]["p"]["devices"] = [99999]  # a scanner that does not exist at this site
    r = c.post("/dashboards/import", data={"csrf": tok},
               files={"file": ("d.json", json.dumps(data).encode(), "application/json")}, follow_redirects=True)
    assert r.status_code == 200 and "Dashboard imported" in r.text
    new = int(re.findall(r'href="/\?d=(\d+)"', r.text)[-1])
    lay = _layout(c, new)
    assert "devices" not in lay["widgets"][0]["p"]
    assert c.post("/dashboards/import", data={"csrf": tok}, files={"file": ("x.json", b"nope", "text/plain")}).status_code == 400


def test_period_override_and_delete(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/?days=7")
    assert r.status_code == 200 and 'value="7" selected' in r.text
    tok = _csrf(c)
    did = int(re.search(r'href="/\?d=(\d+)" class="on"', r.text).group(1))
    r = c.post(f"/dashboards/{did}/action", data={"csrf": tok, "action": "delete"}, follow_redirects=True)
    assert r.status_code == 200  # deleting the last dashboard recreates the role default
    assert "Overview" in r.text


def test_every_chart_has_titled_x_and_y_axes():
    """Trey: every graph has an x and a y axis, both labelled with units."""
    from pathlib import Path

    web = Path(__file__).resolve().parents[1] / "dosetrack" / "web"
    sources = list((web / "templates").glob("*.html")) + [web / "static" / "dashboard.js"]
    calls = 0
    for f in sources:
        text = f.read_text()
        parts = text.split("dtChart(")[1:]
        for part in parts:
            if part.startswith("canvasId"):  # the helper's own definition
                continue
            if part.startswith("cv.id, cfg"):  # v0.12 custom-chart renderer: every cfg uses ax(xTitle) / ax(yTitle)
                n_cfg = text.count("cfg = { type:")
                assert n_cfg >= 4 and text.count("x: ax(data.xTitle") == n_cfg and text.count("y: ax(data.yTitle") == n_cfg
                assert "const ax = (t, extra) => Object.assign({ title: { display: true, text: t } }" in text
                calls += 1
                continue
            calls += 1
            block = part[:3000].split("</script>")[0]
            block = block.split("dtChart(")[0]
            assert re.search(r"\bx:\s*\{(?:[^{}]|\{[^{}]*\})*?title:\s*\{\s*display:\s*true", block, re.S), (f.name, block[:120])
            assert re.search(r"\by:\s*\{(?:[^{}]|\{[^{}]*\})*?title:\s*\{\s*display:\s*true", block, re.S), (f.name, block[:120])
    assert calls >= 10
    skin = (web / "static" / "skinmap.js").read_text()
    assert "Along body (cm" in skin and "cm of skin surface" in skin
    scan = (web / "static" / "scanrange.js").read_text()
    assert "Distance below vertex (cm)" in scan and "Lateral position from midline (cm)" in scan
