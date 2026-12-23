"""v0.6: fleet comparison, drift detection, protocol library, utilization, CT dose simulator."""

import math
import random
import re
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select

from dosetrack.demo import CT_OUTPATIENT, DEVICES, make_ct_rdsr

NOW = datetime.now().replace(microsecond=0, second=0)


def _exam(dev, exam="head", scale=1.0, when=None, seed=0, desc=None, wed=None, operator=None, years=50):
    from dosetrack.ingest import ingest_dataset

    rng = random.Random(seed)
    when = when or NOW - timedelta(days=rng.uniform(1, 60))
    pt = dict(id=f"F{seed}-{dev['station']}", name="Fleet^Test", dob=(when - timedelta(days=years * 365.25)).date(),
              sex="F")
    ds = make_ct_rdsr(pt, when, dev, exam=exam, scale=scale, rng=rng, desc=desc, wed_cm=wed)
    if operator:
        ds.OperatorsName = operator
    return ingest_dataset(ds, "test").study_id


# ----------------------------------------------------------------------------- fleet grid


def test_fleet_grid_flags_the_high_scanner(db):
    from dosetrack import fleet

    k = 0
    for dev, scale in ((DEVICES[3], 1.5), (DEVICES[4], 1.0), (CT_OUTPATIENT, 1.0)):
        for i in range(8):
            _exam(dev, scale=scale * (0.97 + 0.01 * i), seed=k, wed=17)
            k += 1
    with db.session_scope() as s:
        g = fleet.fleet_grid(s, days=90, metric="ctdivol")
        assert [d.label for d in g["devices"]] == ["CT-ED-1", "CT-MAIN-2", "CT-OP-3"]
        row = next(r for r in g["rows"] if r["sp"].name == "CT Head without contrast")
        flags = [c["flag"] for c in row["cells"]]
        assert flags == ["high", None, None]
        assert row["spread"] > 1.3
        # size-normalised metric is available when sizes are known
        g2 = fleet.fleet_grid(s, days=90, metric="ctdivol_norm")
        row2 = next(r for r in g2["rows"] if r["sp"].name == "CT Head without contrast")
        assert all(c["median"] for c in row2["cells"])


def test_size_normalisation_removes_patient_mix(db):
    from dosetrack.fleet import _ctdi_norm
    from dosetrack.models import Study
    from dosetrack.ssde import conversion_factor

    big = Study(ctdivol_max_mgy=20, wed_cm=38, wed_source="image-body")
    assert _ctdi_norm(big) == pytest.approx(20 * conversion_factor(38, "body", False) / conversion_factor(30, "body", False))
    assert _ctdi_norm(Study(ctdivol_max_mgy=20)) is None


# ----------------------------------------------------------------------------- SPC


def _series(vals, n=6):
    start = date(2026, 1, 5)
    return [{"week": start + timedelta(weeks=i), "median": v, "n": n} for i, v in enumerate(vals)]


def test_control_chart_stable_process_has_no_signals():
    from dosetrack.fleet import control_chart

    rng = random.Random(3)
    cc = control_chart(_series([10 + rng.gauss(0, 0.5) for _ in range(30)]))
    assert cc["centre"] == pytest.approx(10, abs=0.4)
    assert sum(1 for p in cc["points"] if p["rules"]) <= 1


def test_control_chart_finds_jump_and_shift():
    from dosetrack.fleet import control_chart

    rng = random.Random(4)
    base = [10 + rng.gauss(0, 0.4) for _ in range(22)]
    cc = control_chart(_series(base + [16] + [10.2] * 0))
    assert "beyond_3sigma" in cc["points"][-1]["rules"]
    shifted = base + [11.0, 11.2, 10.9, 11.1, 11.3, 11.0, 11.2, 11.1]
    cc2 = control_chart(_series(shifted))
    assert any("shift_8" in p["rules"] for p in cc2["points"][-8:])


def test_small_weeks_get_wider_limits():
    from dosetrack.fleet import control_chart

    rng = random.Random(5)
    base = [10 + rng.gauss(0, 0.4) for _ in range(20)]
    pts = _series(base + [11.6])
    cc_full = control_chart(pts)
    pts[-1]["n"] = 3
    cc_small = control_chart(pts)
    assert abs(cc_small["points"][-1]["z"]) < abs(cc_full["points"][-1]["z"])


def test_scan_signals_stores_once_and_notifies(db, monkeypatch):
    from dosetrack import fleet
    from dosetrack.models import FleetSignal

    k = 0
    for w in range(20, -1, -1):
        for i in range(4):
            scale = 1.6 if w <= 1 else 1.0
            _exam(DEVICES[3], "abdpel", scale=scale * (0.98 + 0.01 * i), when=NOW - timedelta(weeks=w, hours=i),
                  seed=1000 + k, wed=30)
            k += 1
    sent = []
    monkeypatch.setattr("dosetrack.notify.send_text", lambda subj, body: sent.append((subj, body)) or True)
    with db.session_scope() as s:
        new = fleet.scan_signals(s, metrics=("ctdivol",))
        assert new and all(sig.direction == "up" for sig in new)
        assert fleet.notify_signals(new) == len(new) and sent and "drift" in sent[0][0]
        assert all(sig.notified for sig in new)
        again = fleet.scan_signals(s, metrics=("ctdivol",))
        assert again == []
        assert s.scalar(select(FleetSignal).where(FleetSignal.rule == "beyond_3sigma")) is not None


# ----------------------------------------------------------------------------- protocol library


def test_library_flags_unused_duplicate_and_retire_flow(db):
    from dosetrack import library
    from dosetrack.models import ProtocolChange, ProtocolMapping, ScannerProtocol, StandardProtocol

    for i in range(4):
        _exam(DEVICES[4], seed=i)                                        # Head^HeadRoutine_NonCon (Adult)
        _exam(DEVICES[4], seed=10 + i, desc="CT HEAD WO ROUTINE V2")    # a second head protocol on the same scanner
    _exam(DEVICES[3], seed=20, when=NOW - timedelta(days=200))         # old, unused
    with db.session_scope() as s:
        for m in s.scalars(select(ProtocolMapping)):  # make sure both names map to the head protocol
            if "HEAD" in m.normalized and m.status != "auto":
                m.standard_protocol_id = s.scalar(select(StandardProtocol.id).where(
                    StandardProtocol.name == "CT Head without contrast"))
                m.status = "approved"
        assert library.refresh(s) == 3
        lib = library.library(s)
        by_name = {r["p"].name: r for r in lib["rows"]}
        assert any(k == "unused" for k, _ in by_name["CT HEAD W/O"]["flags"])
        assert any(k == "duplicate" for k, _ in by_name["CT HEAD WO ROUTINE V2"]["flags"])
        assert lib["counts"]["duplicate"] == 2
        assert "CT Head without contrast" in lib["matrix"]
        old = s.scalar(select(ScannerProtocol).where(ScannerProtocol.name == "CT HEAD W/O"))
        ch = library.set_status(s, old, "retired", "phys", "removed from scanner at annual review")
        assert ch is not None and ch.kind == "retired"
        s.flush()
        assert s.scalar(select(ProtocolChange).where(ProtocolChange.scanner_protocol_id == old.id)) is not None
        old.updated_at = NOW - timedelta(days=30)
        assert "unused" not in [k for k, _ in library.flags(old, set())]
    # used again after retirement -> back to review
    _exam(DEVICES[3], seed=21, when=NOW - timedelta(days=1))
    with db.session_scope() as s:
        library.refresh(s)
        old = s.scalar(select(ScannerProtocol).where(ScannerProtocol.name == "CT HEAD W/O"))
        assert old.status == "review" and "Used again" in old.notes
        assert "CT HEAD W/O" in library.export_csv(s)


# ----------------------------------------------------------------------------- utilization


def test_utilization_report(db):
    from dosetrack import utilization as U

    assert U.shift_of(datetime(2026, 1, 1, 7)).startswith("Day")
    assert U.shift_of(datetime(2026, 1, 1, 15)).startswith("Evening")
    assert U.shift_of(datetime(2026, 1, 1, 2)).startswith("Night")
    base = datetime.combine(date.today() - timedelta(days=3), datetime.min.time())
    for i, (h, op) in enumerate([(9, "Tech^A"), (10, "Tech^A"), (10, "Tech^B"), (16, "Tech^C"), (2, None)]):
        _exam(DEVICES[3], when=base.replace(hour=h), seed=300 + i, operator=op)
    with db.session_scope() as s:
        rep = U.report(s, date.today() - timedelta(days=6), date.today(), "CT")
        assert rep["n"] == 5
        assert sum(sum(r) for r in rep["heat"]) == pytest.approx(5)  # one week window: per-week = counts
        day = next(x for x in rep["shifts"] if x["name"].startswith("Day"))
        assert day["n"] == 3 and day["operators"] == 2 and day["exams_per_op_shift"] == pytest.approx(1.5)
        assert rep["operator_coverage"] == pytest.approx(80)
        dev = rep["devices"][0]
        assert dev["minutes_per_exam"] >= U.TURNOVER_MIN["CT"]
        assert rep["peak"][1] == 10


# ----------------------------------------------------------------------------- simulator


def test_simulator_physics():
    from dosetrack import simulator as S

    b = S.typical("abdpel")
    same = S.evaluate(b, b.scenario())
    assert same["changes"]["ctdivol_mgy"] == 0 and same["scenario"]["noise_hu"] == b.noise_hu
    sc = b.scenario()
    sc.mas_pct = 50
    r = S.evaluate(b, sc)
    assert r["scenario"]["ctdivol_mgy"] == pytest.approx(b.ctdivol_mgy / 2, rel=0.01)
    assert r["scenario"]["noise_hu"] == pytest.approx(b.noise_hu * math.sqrt(2), rel=0.02)
    sc = b.scenario()
    sc.kvp = 100
    assert S.evaluate(b, sc)["scenario"]["ctdivol_mgy"] == pytest.approx(b.ctdivol_mgy * (100 / 120) ** 2.6, rel=0.01)
    sc = b.scenario()
    sc.diameter_cm, sc.tcm = b.diameter_cm + 5, "average"
    r = S.evaluate(b, sc)
    assert r["scenario"]["ctdivol_mgy"] == pytest.approx(b.ctdivol_mgy * math.exp(0.4), rel=0.01)
    assert r["scenario"]["noise_hu"] > b.noise_hu  # modulation doesn't fully compensate
    sc = b.scenario()
    sc.length_cm = b.length_cm * 2
    r = S.evaluate(b, sc)
    assert r["scenario"]["dlp_mgycm"] == pytest.approx(same["scenario"]["dlp_mgycm"] * 2, rel=0.01)
    assert r["scenario"]["e_icrp103_msv"] == same["scenario"]["e_icrp103_msv"]  # organ coefficients fixed range
    assert r["scenario"]["cms_sadlp"] > same["scenario"]["cms_sadlp"]
    head = S.evaluate(S.typical("head"), S.typical("head").scenario())
    assert max(head["scenario"]["organs"], key=head["scenario"]["organs"].get) in ("eye_lens", "brain", "eyes")


def test_simulator_from_study(db):
    from dosetrack import simulator as S
    from dosetrack.models import Study

    sid = _exam(DEVICES[4], "abdpel", wed=28, seed=77)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        b = S.from_study(st)
        main = max((e for e in st.events if not e.is_monitoring and (e.ctdivol_mgy or 0) >= 0.5),
                   key=lambda e: e.ctdivol_mgy)
        assert b.region == "abdpel" and b.ctdivol_mgy == main.ctdivol_mgy and b.diameter_cm == 28
        assert b.length_cm == pytest.approx(main.scanning_length_mm / 10, abs=0.06)


# ----------------------------------------------------------------------------- web


def test_fleet_library_utilization_simulator_pages(db):
    from fastapi.testclient import TestClient

    from dosetrack.auth import create_user
    from dosetrack.models import Device, FleetSignal, ProtocolChange, ScannerProtocol, StandardProtocol
    from dosetrack.web.app import create_app
    from test_web import _client, _login

    sid = None
    for i in range(6):
        sid = _exam(DEVICES[3], seed=500 + i, wed=17)
    with db.session_scope() as s:
        dev = s.scalar(select(Device.id).where(Device.station_name == "CT-ED-1"))
        sp = s.scalar(select(StandardProtocol.id).where(StandardProtocol.name == "CT Head without contrast"))
        s.add(FleetSignal(device_id=dev, standard_protocol_id=sp, metric="ctdivol", rule="beyond_3sigma",
                          week_start=date.today(), value=90, center=60, sigma=5, direction="up"))
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    for url in ("/fleet", "/fleet?metric=noise", f"/fleet/chart?device={dev}&sp={sp}", "/fleet/drift",
                "/library", "/library/changes", "/library.csv", "/utilization", "/utilization?modality=XA",
                "/simulator", f"/simulator?study={sid}",
                f"/simulator?study={sid}&kvp=100&mas_pct=80&tcm=strong&length_cm=20&diameter_cm=18&age=40&sex=M&region=head"):
        assert c.get(url).status_code == 200, url
    tok = re.search(r'name="csrf" value="([^"]+)"', c.get("/library/changes").text).group(1)
    with db.session_scope() as s:
        sig_id = s.scalar(select(FleetSignal.id))
    r = c.post("/library/changes", data={"csrf": tok, "description": "Reference mAs 300 -> 270", "kind": "parameter change",
                                         "device_id": dev, "standard_protocol_id": sp, "signal_id": sig_id,
                                         "changed_on": date.today().isoformat()}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        assert s.scalar(select(ProtocolChange.description)) == "Reference mAs 300 -> 270"
        assert s.get(FleetSignal, sig_id).status == "acknowledged"
    assert "Reference mAs 300" in c.get(f"/fleet/chart?device={dev}&sp={sp}").text
    r = c.post("/fleet/drift", data={"csrf": tok, "id": sig_id, "status": "resolved", "note": "fixed"},
               follow_redirects=False)
    assert r.status_code == 303
    assert c.post("/fleet/drift", data={"csrf": tok, "action": "scan"}, follow_redirects=False).status_code == 303
    assert c.post("/library", data={"csrf": tok, "action": "refresh"}, follow_redirects=False).status_code == 303
    with db.session_scope() as s:
        pid = s.scalar(select(ScannerProtocol.id))
    r = c.post("/library", data={"csrf": tok, "id": pid, "status": "review", "note": "check with lead tech"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        assert s.get(ScannerProtocol, pid).status == "review"

    with db.session_scope() as s:
        create_user(s, "v6", "viewer-pw-12345", "viewer")
    v = TestClient(create_app())
    _login(v, "v6", "viewer-pw-12345")
    assert v.get("/fleet").status_code == 200 and v.get("/simulator").status_code == 200
    assert v.get("/library.csv").status_code == 403
    vtok = re.search(r'name="csrf" value="([^"]+)"', v.get("/users").text).group(1)
    assert v.post("/library/changes", data={"csrf": vtok, "description": "x"}).status_code == 403
    assert v.post("/fleet/drift", data={"csrf": vtok, "action": "scan"}).status_code == 403
