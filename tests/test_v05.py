"""v0.5: CT global noise, CMS1074 eCQM, noise reference levels, fewer false CT alerts."""

import math
import random
import re
from datetime import date, datetime, timedelta

import numpy as np
import pytest
from pydicom.uid import generate_uid
from sqlalchemy import select

from dosetrack.demo import DEVICES, make_ct_rdsr
from test_v03 import _water_slice


def _noisy_slice(sd, mean=40.0, radius_cm=15.0, study_uid=None, desc="ABD PEL 3mm", slice_mm=3.0, seed=1,
                 series_uid=None):
    ds = _water_slice(radius_cm, study_uid=study_uid, desc=desc)
    raw = np.frombuffer(ds.PixelData, dtype=np.uint16).reshape(ds.Rows, ds.Columns).astype(float)
    inside = raw == 1024
    raw[inside] += mean + np.random.default_rng(seed).normal(0, sd, inside.sum())
    ds.PixelData = np.clip(raw, 0, 65535).astype(np.uint16).tobytes()
    ds.SliceThickness = slice_mm
    ds.SeriesInstanceUID = series_uid or generate_uid()
    ds.Modality = "CT"
    return ds


def _ct(db, exam, years=50, wed=None, scale=1.0, pid="Q1", seed=4, when=None):
    from dosetrack.ingest import ingest_dataset

    when = when or datetime(2026, 12, 8, 10)
    pt = dict(id=pid, name="Quality^Test", dob=(when - timedelta(days=years * 365.25)).date(), sex="F")
    rd = make_ct_rdsr(pt, when, DEVICES[3], exam=exam, wed_cm=wed, scale=scale, rng=random.Random(seed))
    return ingest_dataset(rd, "test").study_id, rd.StudyInstanceUID


# ----------------------------------------------------------------------------- global noise


@pytest.mark.parametrize("sd", [8, 15, 30])
def test_global_noise_matches_known_noise(sd):
    from dosetrack.imagequality import effective_diameter_from_dataset, global_noise_from_dataset

    ds = _noisy_slice(sd)
    assert global_noise_from_dataset(ds) == pytest.approx(sd, rel=0.06)
    assert effective_diameter_from_dataset(ds) == pytest.approx(30, abs=0.8)


def test_noise_ignores_air_lung_and_bone():
    """Pixels outside the soft-tissue range don't change the answer."""
    from dosetrack.imagequality import global_noise_from_dataset

    ds = _noisy_slice(12)
    raw = np.frombuffer(ds.PixelData, dtype=np.uint16).reshape(512, 512).copy()
    raw[200:260, 200:260] = 1024 - 800  # lung
    raw[300:320, 240:300] = 1024 + 900  # bone
    ds.PixelData = raw.tobytes()
    assert global_noise_from_dataset(ds) == pytest.approx(12, rel=0.07)


def test_series_noise_is_normalised_to_3mm_and_best_series_wins():
    from dosetrack.imagequality import normalised, record_image
    from dosetrack.models import Study

    assert normalised(10, 5.0) == pytest.approx(10 * math.sqrt(5 / 3), abs=0.05)
    st = Study(modality="CT")
    thin, thick = generate_uid(), generate_uid()
    for i in range(3):
        record_image(st, _noisy_slice(20, series_uid=thin, slice_mm=1.0, seed=i), 20.0)
    assert record_image(st, _noisy_slice(10, series_uid=thick, slice_mm=5.0), 10.0)
    assert st.noise_series[thin]["n"] == 3
    assert st.global_noise_hu == pytest.approx(min(20 * math.sqrt(1 / 3), 10 * math.sqrt(5 / 3)), abs=0.1)
    scout = _noisy_slice(5, desc="Topogram")
    assert not record_image(st, scout, 5.0)
    bolus = _noisy_slice(5, desc="SmartPrep monitoring")
    assert not record_image(st, bolus, 5.0)


# ----------------------------------------------------------------------------- CMS1074


def test_size_adjusted_dose_formula():
    from dosetrack.ecqm import size_adjusted_dlp

    assert size_adjusted_dlp(600, 28.1, 0.008, 28.1) == pytest.approx(600)
    # 5 cm larger than expected: DLP is scaled down by exp(-50 mm x 0.008)
    assert size_adjusted_dlp(600, 33.1, 0.008, 28.1) == pytest.approx(600 * math.exp(-0.4))
    assert size_adjusted_dlp(600, 23.1, 0.008, 28.1) == pytest.approx(600 * math.exp(0.4))


def test_cms_status_from_images(db):
    from dosetrack.models import Study
    from dosetrack.ssde import ingest_ct_image

    sid, uid = _ct(db, "abdpel")
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert st.cms_category == "LA31753-9" and st.cms_category_source == "protocol"
        assert st.cms_status == "incomplete" and "global noise" in st.cms_detail
    with db.session_scope() as s:
        status, detail = ingest_ct_image(s, _noisy_slice(12, radius_cm=14, study_uid=uid))
        assert status == "stored" and "noise" in detail
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert st.global_noise_hu == pytest.approx(12, rel=0.08)
        assert st.effective_diameter_cm == pytest.approx(28, abs=0.8)
        expect = st.dlp_total_mgycm * math.exp(-((st.effective_diameter_cm - 28.1) * 10) * 0.008)
        assert st.cms_size_adjusted_dlp == pytest.approx(expect, abs=0.2)
        assert st.cms_status == ("fail" if expect >= 644 else "pass")
    # a noisy exam fails on image quality even at low dose
    sid2, uid2 = _ct(db, "abdpel", pid="Q2", scale=0.4, seed=9)
    with db.session_scope() as s:
        ingest_ct_image(s, _noisy_slice(35, radius_cm=14, study_uid=uid2))
    with db.session_scope() as s:
        st = s.get(Study, sid2)
        assert st.cms_status == "fail" and "global noise" in st.cms_detail


def test_cms_exclusions_and_manual_category(db):
    from dosetrack import ecqm
    from dosetrack.models import Study

    kid, _ = _ct(db, "abdpel", years=12, pid="Q3")
    sid, _ = _ct(db, "head", pid="Q4")
    with db.session_scope() as s:
        assert s.get(Study, kid).cms_status == "excluded"
        st = s.get(Study, sid)
        assert st.cms_category == "LA31763-8"
        st.cms_category, st.cms_category_source = ecqm.FULL_BODY, "manual"
        ecqm.update_study(st, s)
        assert st.cms_status == "excluded"
        st.cms_category_source = None  # back to the protocol
        ecqm.update_study(st, s)
        assert st.cms_category == "LA31763-8"


def test_cms_parameters_are_editable_and_recalculate(db):
    from dosetrack import ecqm
    from dosetrack.models import CmsCategoryParam, Study

    sid, _ = _ct(db, "abdpel")
    with db.session_scope() as s:
        st = s.get(Study, sid)
        st.effective_diameter_cm, st.global_noise_hu = 32.0, 10.0
        ecqm.update_study(st, s)
        first = st.cms_size_adjusted_dlp
        s.get(CmsCategoryParam, "LA31753-9").expected_diameter_cm = 32.0
        ecqm.recompute_all(s)
        assert st.cms_size_adjusted_dlp == pytest.approx(st.dlp_total_mgycm, abs=0.1)
        assert first < st.cms_size_adjusted_dlp


def test_cms_report_and_csv(db):
    from dosetrack import ecqm
    from dosetrack.models import Study

    ids = []
    for i in range(4):
        sid, _ = _ct(db, "abdpel", pid=f"R{i}", seed=20 + i, scale=0.6 + i * 0.4)
        ids.append(sid)
    with db.session_scope() as s:
        for i, sid in enumerate(ids):
            st = s.get(Study, sid)
            st.effective_diameter_cm, st.global_noise_hu = 28.1, 10.0 + i
        rep = ecqm.report(s, date(2026, 12, 1), date(2026, 12, 31))
        assert rep["den"] == 4
        row = rep["rows"][0]
        assert row["code"] == "LA31753-9" and row["num"] == sum(
            1 for sid in ids if s.get(Study, sid).dlp_total_mgycm >= 644)
        text = ecqm.export_csv(s, date(2026, 12, 1), date(2026, 12, 31))
    assert text.splitlines()[0].startswith("accession_number,study_date")
    assert len(text.strip().splitlines()) == 5


# ----------------------------------------------------------------------------- fewer false alerts


def test_bolus_tracking_series_left_out_of_summed_ctdivol(db):
    from dosetrack.dosimetry import is_monitoring_series
    from dosetrack.models import Study

    assert is_monitoring_series("SmartPrep", None, 30)
    assert is_monitoring_series("Monitoring", "Stationary Acquisition", 20)
    assert is_monitoring_series("Bolus Tracking", "Spiral Acquisition", 5)
    assert is_monitoring_series(None, "Stationary Acquisition", 25)
    assert not is_monitoring_series("Brain Perfusion", "Stationary Acquisition", 250)
    assert not is_monitoring_series("Abdomen", "Spiral Acquisition", 12)
    assert not is_monitoring_series("CT biopsy guidance", "Stationary Acquisition", 30)

    # find a seed whose chest exam has a bolus-tracking series
    for seed in range(40):
        rng = random.Random(seed)
        rd = make_ct_rdsr(dict(id=f"B{seed}", name="Bolus^Test", dob=date(1970, 1, 1), sex="M"),
                          datetime(2026, 12, 9, 9), DEVICES[4], exam="chest", rng=rng, wed_cm=30)
        if any("Stationary" in str(ev) for ev in rd.ContentSequence):
            break
    from dosetrack.ingest import ingest_dataset

    sid = ingest_dataset(rd, "test").study_id
    with db.session_scope() as s:
        st = s.get(Study, sid)
        mon = [e for e in st.events if e.is_monitoring]
        assert len(mon) == 1
        main = [e.ctdivol_mgy for e in st.events if not e.is_monitoring]
        assert st.ctdivol_sum_mgy == pytest.approx(sum(main))
        assert st.monitoring_ctdivol_mgy == pytest.approx(mon[0].ctdivol_mgy, abs=0.01)
        assert st.dlp_total_mgycm >= sum(e.dlp_mgycm for e in st.events) - 0.01  # DLP keeps every series
        assert st.ssde_max_mgy == max(e.ssde_mgy for e in st.events if e.ssde_mgy and not e.is_monitoring)
        assert all(r != "monitoring" for r in (st.organ_doses or {}).get("regions", []))


def test_monitoring_series_does_not_fire_per_series_rule(db):
    from dosetrack.alerts import evaluate_study
    from dosetrack.models import Alert, AlertRule, Study

    sid, _ = _ct(db, "chest", wed=None)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        ev = st.events[1] if len(st.events) > 1 else st.events[0]
        ev.protocol, ev.ctdivol_mgy, ev.is_monitoring = "SureStart", 90.0, True
        r = AlertRule(name="t torso 50", modality="CT", scope="event", metric="ctdivol_mgy", threshold=60,
                      severity="warning", region="nonhead", enabled=True)
        s.add(r)
        s.flush()
        evaluate_study(s, st)
        assert s.scalar(select(Alert).where(Alert.rule_id == r.id)) is None
        r.include_monitoring = True
        evaluate_study(s, st)
        assert s.scalar(select(Alert).where(Alert.rule_id == r.id)) is not None


def test_size_adjusted_ctdivol_threshold(db):
    from dosetrack.alerts import effective_threshold, evaluate_study
    from dosetrack.models import Alert, AlertRule, Study
    from dosetrack.ssde import conversion_factor

    rule_name = "CT adult torso CTDIvol > 50 mGy"
    big, _ = _ct(db, "abdpel", wed=40, scale=4.0, pid="S1")   # ~ 50-70 mGy in a large patient
    small, _ = _ct(db, "abdpel", wed=22, scale=4.0, pid="S2")
    with db.session_scope() as s:
        r = s.scalar(select(AlertRule).where(AlertRule.name == rule_name))
        assert r.size_adjusted and r.reference_diameter_cm == 30
        st_big, st_small = s.get(Study, big), s.get(Study, small)
        ev = max(st_big.events, key=lambda e: e.ctdivol_mgy)
        thr, note = effective_threshold(r, ev, st_big)
        assert thr == pytest.approx(50 * conversion_factor(30, "body", False) / conversion_factor(40, "body", False),
                                    abs=0.1)
        assert "size-adjusted" in note
        evs = max(st_small.events, key=lambda e: e.ctdivol_mgy)
        thr_s, _ = effective_threshold(r, evs, st_small)
        assert thr_s < 50 < thr
        fired = {a.study_id: a for a in s.scalars(select(Alert).where(Alert.rule_id == r.id))}
        assert (ev.ctdivol_mgy > thr) == (big in fired)
        assert (evs.ctdivol_mgy > thr_s) == (small in fired)
        if small in fired:
            assert fired[small].threshold == pytest.approx(thr_s, abs=0.1)


def test_size_band_filter(db):
    from dosetrack.alerts import _size_ok
    from dosetrack.models import AlertRule, Study

    r = AlertRule(size_min_cm=35)
    assert not _size_ok(r, Study(wed_cm=30)) and _size_ok(r, Study(wed_cm=36)) and not _size_ok(r, Study())
    r2 = AlertRule(size_max_cm=35)
    assert _size_ok(r2, Study(wed_cm=30)) and _size_ok(r2, Study()) and not _size_ok(r2, Study(wed_cm=35))


# ----------------------------------------------------------------------------- noise reference levels


def test_noise_reference_status_and_median(db):
    from dosetrack import imagequality
    from dosetrack.models import Study

    ids = [_ct(db, "head", pid=f"N{i}", seed=30 + i)[0] for i in range(11)]
    with db.session_scope() as s:
        for i, sid in enumerate(ids):
            s.get(Study, sid).global_noise_hu = 5.0 + i * 0.2
        st = s.get(Study, ids[0])
        sp = st.standard_protocol
        assert imagequality.noise_status(st) is None
        assert imagequality.set_reference_from_median(s, sp) == pytest.approx(6.0)
        stat = imagequality.noise_status(st)
        assert stat["state"] == "ok"
        st.global_noise_hu = 8.0
        assert imagequality.noise_status(st)["state"] == "high"
        st.global_noise_hu = 4.0
        assert imagequality.noise_status(st)["state"] == "low"
        rows = imagequality.protocol_quality(s)
        head = next(r for r in rows if r["name"] == sp.name)
        assert head["n_noise"] == 11 and head["ref"] == 6.0


def test_pacs_sampling_spreads_slices():
    from dosetrack.pacs import _spread

    items = list(range(100))
    assert _spread(items, 1) == [50]
    five = _spread(items, 5)
    assert len(five) == 5 and 50 in five and min(five) < 30 and max(five) > 70
    assert _spread([1, 2], 5) == [2, 1] or sorted(_spread([1, 2], 5)) == [1, 2]


# ----------------------------------------------------------------------------- web


def test_quality_pages_and_permissions(db):
    from fastapi.testclient import TestClient

    from dosetrack.auth import create_user
    from dosetrack.models import AuditLog, StandardProtocol, Study
    from dosetrack.web.app import create_app
    from test_web import _client, _login

    sid, _ = _ct(db, "abdpel")
    with db.session_scope() as s:
        st = s.get(Study, sid)
        st.effective_diameter_cm, st.global_noise_hu = 28.0, 11.0
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    for url in ("/quality", "/quality/noise", "/quality/settings", "/quality/cms1074.csv", f"/studies/{sid}",
                "/rules/2", "/protocols/standard/1"):
        r = c.get(url)
        assert r.status_code == 200, url
    page = c.get(f"/studies/{sid}").text
    assert "Image quality and CMS1074" in page and "Abdomen and pelvis, routine dose" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(f"/studies/{sid}/cms-category", data={"csrf": tok, "cms_category": "LA31754-7"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert st.cms_category == "LA31754-7" and st.cms_category_source == "manual"
        sp_id = s.scalar(select(StandardProtocol.id).where(StandardProtocol.name == "CT Head without contrast"))
        assert s.scalar(select(AuditLog).where(AuditLog.action == "cms_category_set")) is not None
    r = c.post("/quality/noise", data={"csrf": tok, "sp_id": sp_id, "action": "set", "noise_ref_hu": "6.5"},
               follow_redirects=False)
    assert r.status_code == 303
    r = c.post("/quality/settings", data={"csrf": tok, "beta|LA31753-9": "0.008", "dk|LA31753-9": "29.5",
                                          "source": "test"}, follow_redirects=False)
    assert r.status_code == 303 and "Saved+1+changes" in r.headers["location"]
    with db.session_scope() as s:
        assert s.get(StandardProtocol, sp_id).noise_ref_hu == 6.5
    csv_text = c.get("/quality/cms1074.csv").text
    assert "LA31754-7" in csv_text

    with db.session_scope() as s:
        create_user(s, "v5", "viewer-pw-12345", "viewer")
    v = TestClient(create_app())
    _login(v, "v5", "viewer-pw-12345")
    assert v.get("/quality").status_code == 200
    assert v.get("/quality/cms1074.csv").status_code == 403
    vtok = re.search(r'name="csrf" value="([^"]+)"', v.get("/users").text).group(1)
    assert v.post("/quality/settings", data={"csrf": vtok}).status_code == 403


def test_rule_form_saves_false_alert_controls(db):
    from dosetrack.models import AlertRule
    from test_web import _client, _login

    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    page = c.get("/rules/new").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post("/rules/new", data={"csrf": tok, "name": "Large adult torso", "metric": "ctdivol_mgy",
                                   "scope": "event", "threshold": "70", "severity": "warning", "enabled": "1",
                                   "size_adjusted": "1", "reference_diameter_cm": "35", "size_min_cm": "35"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        rule = s.scalar(select(AlertRule).where(AlertRule.name == "Large adult torso"))
        assert rule.size_adjusted and rule.reference_diameter_cm == 35 and rule.size_min_cm == 35
        assert not rule.include_monitoring
