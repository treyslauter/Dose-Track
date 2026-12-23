"""v0.12: build-your-own dashboard charts, click-through from charts to the studies behind them."""

import json
import re

from tests.test_v07 import _login, _tech_setup


def _populate():
    from dosetrack.demo import generate_population
    from dosetrack.ingest import ingest_dataset

    for ds in generate_population(n_patients=25, days=60, seed=3, n_peds=6):
        ingest_dataset(ds, "test")


def _phys(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _populate()
    _login(c, "phys", "physicist-pw-123")
    c.get("/")
    return c


def _dash_id(c):
    return int(re.search(r'data-dash="(\d+)"', c.get("/").text).group(1))


def _csrf(c):
    return re.search(r'name="csrf" value="([^"]+)"', c.get("/").text).group(1)


def test_clean_spec_and_problems():
    from dosetrack.chartbuilder import clean_spec, problems

    sp = clean_spec({"level": "nope", "chart": "pie", "x": "ev_kvp", "y": "dlp_total", "group": "bogus",
                     "filters": {"modality": "MR", "days": "99999", "devices": ["1", "x", 2]},
                     "where": [{"field": "age", "op": "drop table", "value": "1"}, {"field": "age", "op": ">", "value": "18"}],
                     "ref": {"value": "25", "label": "DRL"}})
    assert sp["level"] == "study" and sp["chart"] == "bar"
    assert "x" not in sp  # event field not allowed on study rows
    assert "group" not in sp and sp["filters"] == {"days": 3650, "devices": [1, 2]}
    assert sp["where"] == [{"field": "age", "op": ">", "value": "18"}] and sp["ref"] == {"value": 25.0, "label": "DRL"}
    assert problems(sp)  # bar needs a category on x
    assert not problems(clean_spec({"chart": "bar", "x": "scanner", "y": "dlp_total", "agg": "median"}))
    assert problems(clean_spec({"chart": "scatter", "x": "scanner", "y": "dlp_total"}))
    assert not problems(clean_spec({"chart": "hist", "x": "dlp_total"}))


def test_every_chart_type_and_idea_computes_with_axis_titles(db, tmp_path):
    from dosetrack.chartbuilder import IDEAS, compute

    _phys(db, tmp_path)
    specs = [v[1] for v in IDEAS.values()] + [
        {"chart": "line", "x": "date", "bucket": "day", "y": "dlp_total", "agg": "p75", "filters": {"modality": "CT"}},
        {"chart": "hist", "x": "ctdivol_max", "group": "sex", "filters": {"modality": "CT"}, "ref": {"value": 25}},
        {"chart": "table", "x": "std_protocol", "y": "dlp_total", "filters": {"modality": "CT"}},
        {"chart": "number", "y": "kar_total", "agg": "max"},
        {"chart": "bar", "x": "ev_kvp_cat", "level": "event", "agg": "count", "where": [{"field": "ev_kvp", "op": ">=", "value": "80"}]},
    ]
    with db.session_scope() as s:
        for sp in specs:
            d = compute(s, sp, 90)
            assert "need" not in d, (sp, d.get("need"))
            assert d["title"] and d["spec"]["chart"] == d["chart"]
            if d["chart"] not in ("number", "table") and not d.get("empty") and d["n"]:
                assert d["xTitle"] and re.search(r"\(.+\)", d["yTitle"]), (d["xTitle"], d["yTitle"])
                if d["chart"] in ("scatter", "hist", "line"):  # number / time axes carry a unit; categories have none
                    assert re.search(r"\(.+\)", d["xTitle"]), d["xTitle"]
        d = compute(s, {"chart": "box", "x": "scanner", "y": "dlp_total", "filters": {"modality": "CT"}}, 90)
        st = [x for x in d["series"][0]["stats"] if x][0]
        assert st[0] <= st[1] <= st[2] <= st[3] <= st[4] and st[5] >= 1


def test_drill_matches_the_hovered_number(db, tmp_path):
    from dosetrack.chartbuilder import compute, drill

    _phys(db, tmp_path)
    with db.session_scope() as s:
        sp = {"chart": "bar", "x": "scanner", "agg": "count", "filters": {"modality": "CT"}}
        d = compute(s, sp, 90)
        lab, n = d["labels"][0], d["series"][0]["data"][0]
        rows, total = drill(s, sp, 90, x=lab)
        assert total == n and all(r.device.label == lab for r in rows)
        h = compute(s, {"chart": "hist", "x": "dlp_total", "filters": {"modality": "CT"}}, 90)
        tot = 0
        for i, cnt in enumerate(h["series"][0]["data"]):
            _, k = drill(s, {"chart": "hist", "x": "dlp_total", "filters": {"modality": "CT"}}, 90,
                         lo=h["lo"] + h["step"] * i, hi=h["lo"] + h["step"] * (i + 1), hi_incl=i == 19)
            tot += k
        assert tot == sum(h["series"][0]["data"])


def test_preview_and_drill_endpoints_and_custom_widget(db, tmp_path):
    from dosetrack import dashboards as dash

    c = _phys(db, tmp_path)
    did, tok = _dash_id(c), _csrf(c)
    spec = {"chart": "bar", "x": "scanner", "y": "dlp_total", "agg": "median", "filters": {"modality": "CT"}}
    r = c.post("/dashboards/preview", data={"csrf": tok, "d": did, "spec": json.dumps(spec)})
    assert r.status_code == 200 and r.json()["labels"] and r.json()["yTitle"].startswith("Median DLP (total) (mGy·cm)")
    assert c.post("/dashboards/preview", data={"d": did, "spec": "{}"}).status_code in (400, 403)  # CSRF required
    # save a dashboard with a custom widget; it renders server-side with its data
    layout = {"name": "Mine", "filters": {"days": 90}, "widgets": [{"id": "abc", "type": "custom", "w": 2, "p": {"spec": spec}}]}
    r = c.post(f"/dashboards/{did}/save", data={"csrf": tok, "layout": json.dumps(layout)}, follow_redirects=True)
    assert r.status_code == 200 and 'class="custom-chart" id="c-abc"' in r.text and "Median DLP (total) by scanner" in r.text
    assert dash.WIDGETS["custom"]["cat"] == "Build your own"
    lab = r.text.split('"labels": [')[1].split('"')[1] if '"labels": [' in r.text else None
    # click-through pages
    q = {"d": did, "spec": json.dumps(spec), "title": "Median DLP", "what": "Scanner"}
    if lab:
        q["x"] = lab
    r = c.get("/dashboards/drill", params=q)
    assert r.status_code == 200 and "Studies behind this point" in r.text and "matching" in r.text
    r = c.get("/dashboards/drill", params={"modality": "CT", "date_from": "2000-01-01", "field": "dlp_total", "lo": 0, "hi": 1e9})
    assert r.status_code == 200 and re.search(r"(\d+) matching", r.text).group(1) != "0"


def test_builtin_widgets_carry_drill_info(db, tmp_path):
    from dosetrack import dashboards as dash

    c = _phys(db, tmp_path)
    tok = _csrf(c)
    r = c.post("/dashboards/new", data={"csrf": tok, "source": "preset:ct"}, follow_redirects=True)
    assert r.status_code == 200
    blobs = [json.loads(m) for m in re.findall(r'<script type="application/json" id="d-[^"]+">(.*?)</script>', r.text, re.S)]
    assert any(b.get("drill", {}).get("start") for b in blobs)  # trend / volume
    assert any(b.get("drill", {}).get("field") for b in blobs if "counts" in b)  # distribution
    assert set(dash.METRICS) <= set(__import__("dosetrack.chartbuilder", fromlist=["x"]).METRIC_FIELD)


def test_every_page_chart_is_clickable():
    from pathlib import Path

    web = Path(__file__).resolve().parents[1] / "dosetrack" / "web"
    for name in ("utilization.html", "patient.html", "fleet_chart.html", "analytics.html", "study.html"):
        assert "onClick" in (web / "templates" / name).read_text(), name
    js = (web / "static" / "dashboard.js").read_text()
    assert js.count("onClick") >= 7
    charts = (web / "static" / "charts.js").read_text()
    assert "defaultLabel" in charts and "cursor" in charts
