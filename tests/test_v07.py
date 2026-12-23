"""v0.7 audit fixes."""
import math

from dosetrack import skindose
from dosetrack.alerts import DEFAULT_RULES, _rx
from dosetrack.dosimetry import ct_event_effective_dose, is_monitoring_series
from dosetrack.imagequality import is_diagnostic_image
from pydicom.dataset import Dataset


def test_pediatric_body_dlp_in_16cm_phantom_is_converted():
    e32 = ct_event_effective_dose(100, "Chest", None, "body", 5)
    e16 = ct_event_effective_dose(100, "Chest", None, "head", 5)
    assert math.isclose(e32, 100 * 0.018)
    assert math.isclose(e16, 0.5 * 100 * 0.018)
    # head k-factors are already normalised to the 16 cm phantom
    assert math.isclose(ct_event_effective_dose(100, "Head", None, "head", 30), 100 * 0.0021)


def test_wide_beam_volume_scan_is_not_bolus_tracking():
    assert not is_monitoring_series("Head Routine", "Stationary Acquisition", 45, 160)
    assert is_monitoring_series("Head CTA", "Stationary Acquisition", 20, 10)
    assert is_monitoring_series("SmartPrep", "Stationary Acquisition", 20, 160)


def _ds(desc):
    ds = Dataset()
    ds.SeriesDescription = desc
    ds.ImageType = ["ORIGINAL", "PRIMARY", "AXIAL"]
    return ds


def test_low_dose_and_screening_series_are_diagnostic():
    assert is_diagnostic_image(_ds("LOW DOSE CHEST 1.25"))
    assert is_diagnostic_image(_ds("LUNG SCREENING"))
    assert not is_diagnostic_image(_ds("Dose Report"))
    assert not is_diagnostic_image(_ds("Topogram 0.6"))


def test_aapm_age_gap_closed_and_prospective_cardiac_rule():
    by = {r["name"]: r for r in DEFAULT_RULES}
    assert by["CT adult head CTDIvol > 80 mGy"]["age_min"] == 6
    assert by["CT adult torso CTDIvol > 50 mGy"]["age_min"] == 10
    pat = by["CT cardiac (prospective) CTDIvol > 50 mGy"]["protocol_include"]
    assert _rx(pat, "Cardiac CTA Sequenced Acquisition")
    assert _rx(pat, "CCTA Stationary Acquisition")
    assert not _rx(pat, "Cardiac CTA Spiral Acquisition")
    assert not _rx(pat, "Abdomen Sequenced Acquisition")


class _Ev:
    def __init__(self, **kw):
        base = dict(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=0.0, secondary_angle_deg=0.0,
                    source_isocenter_mm=750.0, source_rp_mm=600.0, table_longitudinal_mm=None,
                    table_lateral_mm=None, table_height_mm=None)
        base.update(kw)
        self.__dict__.update(base)


def test_kar_calibration_factor_scales_skin_dose():
    ev = [_Ev()]
    a = skindose.compute(ev, 73)
    b = skindose.compute(ev, 73, kar_correction=0.8, kap_correction=0.8)
    assert math.isclose(b.psd_gy, a.psd_gy * 0.8, rel_tol=0.02)
    assert any("calibration" in n for n in b.notes)


# ----------------------------------------------------------------------------- technologist role
import random as _random
import re as _re
from datetime import datetime as _dt, timedelta as _td

from fastapi.testclient import TestClient


def _tech_setup(db, tmp_path):
    from dosetrack.auth import create_user
    from dosetrack.demo import DEVICES, make_fluoro_rdsr
    from dosetrack.ingest import ingest_dataset
    from dosetrack.web.app import create_app

    with db.session_scope() as s:
        create_user(s, "tech", "technologist-pw-1", "technologist")
        create_user(s, "phys", "physicist-pw-123", "physicist")
    when = _dt.now() - _td(hours=2)
    ds = make_fluoro_rdsr(dict(id="T1", name="Tech^Test", dob=_dt(1950, 1, 1).date(), sex="M"), when, DEVICES[0],
                          target_kar_gy=6, fluoro_min=30, desc="Emb", rng=_random.Random(5))
    ingest_dataset(ds, "test")
    return TestClient(create_app())


def _login(c, u, pw):
    assert c.post("/login", data={"username": u, "password": pw, "next": "/"}, follow_redirects=False).status_code == 303


def _csrf(c, path):
    return _re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def test_technologist_home_reason_and_prior_dose(db, tmp_path):
    from dosetrack.models import Alert

    c = _tech_setup(db, tmp_path)
    _login(c, "tech", "technologist-pw-1")
    r = c.get("/", follow_redirects=False)  # v0.11: technologists land on their own (customisable) dashboard
    assert r.status_code == 200 and "Exams on my scanners" in r.text
    home = c.get("/tech")
    assert home.status_code == 200 and "Alerts waiting for your reason" in home.text
    # physicist-only pages stay closed
    assert c.get("/rules/1").status_code == 403
    with db.session_scope() as s:
        a = s.query(Alert).filter(Alert.severity != "critical").first() or s.query(Alert).first()
        aid = a.id
    tok = _csrf(c, "/tech")
    r = c.post(f"/alerts/{aid}/reason", data={"csrf": tok, "reason_code": "complex_procedure", "reason_text": "CTO",
                                              "next": "/tech"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        a = s.get(Alert, aid)
        assert a.reason_code == "complex_procedure" and a.reason_by == "tech"
    # techs cannot acknowledge
    r = c.post(f"/alerts/{aid}", data={"csrf": tok, "action": "acknowledge"}, follow_redirects=False)
    assert r.status_code == 403
    p = c.get("/tech/prior?q=T1", follow_redirects=True)
    assert p.status_code == 200 and "Fluoro Ka,r, last 60 days" in p.text and "high" in p.text


def test_physicist_acknowledges_explained_alerts(db, tmp_path):
    from dosetrack.models import Alert

    c = _tech_setup(db, tmp_path)
    with db.session_scope() as s:
        alerts = s.query(Alert).all()
        for a in alerts:
            a.reason_code = "complex_procedure"
        routine = [a.id for a in alerts if a.severity != "critical" and not a.requires_followup]
        kept = [a.id for a in alerts if a.id not in routine]
    _login(c, "phys", "physicist-pw-123")
    page = c.get("/alerts")
    assert "Tech reason" in page.text
    tok = _csrf(c, "/alerts")
    assert c.post("/alerts-ack-explained", data={"csrf": tok}, follow_redirects=False).status_code == 303
    with db.session_scope() as s:
        for i in routine:
            assert s.get(Alert, i).status == "acknowledged"
        for i in kept:
            assert s.get(Alert, i).status == "open"


def test_head_and_neck_uses_aapm96_head_neck_k():
    from dosetrack.dosimetry import classify_region, is_head_region

    assert classify_region("CTA Head and Neck") == "head_neck"
    assert classify_region("Head") == "head"
    assert is_head_region(None, "CTA Head Neck", "head")
    assert math.isclose(ct_event_effective_dose(1000, None, "CTA Head and Neck", "head", 40), 3.1)
