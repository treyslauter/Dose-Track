"""v0.3: skin dose maps, SSDE / water-equivalent diameter, letters, registry benchmarking, schema upgrade."""

import csv
import io
import math
import random
from datetime import date, datetime, timedelta

import numpy as np
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid
from sqlalchemy import select

from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
from dosetrack.models import IrradiationEvent as Ev


# ----------------------------------------------------------------------------- skin dose


def test_single_posterior_beam_psd():
    from dosetrack.skindose import compute

    r = compute([Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=0, secondary_angle_deg=0,
                    source_isocenter_mm=750)], 73)
    # (60/64)^2 inverse square x BSF 1.3 x 1.06 x table 0.8
    assert r.psd_gy == pytest.approx((60 / 64) ** 2 * 1.3 * 1.06 * 0.8, rel=0.01)
    assert r.peak_location.startswith("posterior")
    assert r.geometry_complete == 1.0


def test_lateral_beam_hits_right_side_without_table():
    from dosetrack.skindose import compute

    r = compute([Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=90, secondary_angle_deg=0,
                    source_isocenter_mm=750)], 73)
    assert r.peak_location.startswith("right lateral")  # LAO 90: detector on the left, source on the right
    assert r.psd_gy == pytest.approx((60 / 58) ** 2 * 1.3 * 1.06, rel=0.01)


def test_field_size_from_kap_and_table_motion_spreads_dose():
    from dosetrack.skindose import compute

    still = [Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=0, secondary_angle_deg=0,
                source_isocenter_mm=750, table_longitudinal_mm=1000) for _ in range(3)]
    moved = [Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=0, secondary_angle_deg=0,
                source_isocenter_mm=750, table_longitudinal_mm=1000 + 200 * i) for i in range(3)]
    r1, r2 = compute(still, 73), compute(moved, 73)
    assert r1.psd_gy == pytest.approx(3 * r2.psd_gy, rel=0.02)
    # 100 cm2 at the reference point -> roughly 10 x 10 cm patch on the back (1 cm rows)
    lit_rows = sum(1 for row in r1.grid_mgy if any(row))
    assert 9 <= lit_rows <= 12


def test_missing_geometry_uses_defaults_and_says_so():
    from dosetrack.skindose import compute

    r = compute([Ev(rp_dose_gy=0.5, dap_gycm2=None)], None)
    assert r.psd_gy > 0
    text = " ".join(r.notes)
    assert "gantry angles" in text and "KAP" in text and "weight" in text
    assert r.geometry_complete == 0.0


def test_ingest_builds_skin_map_and_psd_alert(db):
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Alert, SkinDoseMap, Study

    rng = random.Random(1)
    pt = dict(id="SKIN1", name="Skin^Test", dob=date(1960, 1, 1), sex="M", weight=80)
    ds = make_fluoro_rdsr(pt, datetime(2026, 12, 1, 10), DEVICES[0], target_kar_gy=6.0, fluoro_min=50,
                          desc="TIPS CREATION", rng=rng, n_events=30)
    res = ingest_dataset(ds, "test")
    with db.session_scope() as s:
        st = s.get(Study, res.study_id)
        m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == st.id))
        assert m is not None and st.psd_gy == m.psd_gy
        assert 1.0 < st.psd_gy < 6.0 * 1.4  # spread over several views, but in the right range
        assert m.geometry_complete == 1.0
        titles = [a.title for a in s.scalars(select(Alert).where(Alert.study_id == st.id))]
        assert any("peak skin dose" in t for t in titles)


def test_head_procedure_uses_head_phantom(db):
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import SkinDoseMap

    pt = dict(id="SKIN2", name="Head^Test", dob=date(1960, 1, 1), sex="F", weight=70)
    ds = make_fluoro_rdsr(pt, datetime(2026, 12, 1, 10), DEVICES[0], target_kar_gy=2.0, fluoro_min=30,
                          desc="CEREBRAL ANEURYSM COILING", rng=random.Random(2), n_events=12)
    res = ingest_dataset(ds, "test")
    with db.session_scope() as s:
        m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == res.study_id))
        assert m.phantom["a_cm"] == pytest.approx(7.8)


# ----------------------------------------------------------------------------- SSDE


def test_conversion_factors():
    from dosetrack.ssde import conversion_factor

    assert conversion_factor(30, "body", False) == pytest.approx(3.704369 * math.exp(-0.03671937 * 30))
    assert conversion_factor(16, "head", False) == pytest.approx(1.874799 * math.exp(-0.03871313 * 16))
    assert conversion_factor(16, "head", True) == pytest.approx(1.9852 * math.exp(-0.0486 * 16))
    assert conversion_factor(60, "body", False) == conversion_factor(45, "body", False)  # clamped


def test_rdsr_wed_gives_calculated_ssde(db):
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Study

    pt = dict(id="SSDE1", name="Size^Test", dob=date(1980, 1, 1), sex="F")
    ds = make_ct_rdsr(pt, datetime(2026, 12, 2, 9), DEVICES[4], exam="abdpel", rng=random.Random(5), wed_cm=28.0)
    res = ingest_dataset(ds, "test")
    with db.session_scope() as s:
        st = s.get(Study, res.study_id)
        assert st.wed_cm == 28.0 and st.wed_source == "rdsr"
        ev = max(st.events, key=lambda e: e.ctdivol_mgy or 0)
        assert ev.ssde_source == "calculated"
        assert ev.ssde_mgy == pytest.approx(ev.ctdivol_mgy * 3.704369 * math.exp(-0.03671937 * 28), abs=0.01)
        assert st.ssde_max_mgy == ev.ssde_mgy


def _water_slice(radius_cm=15.0, pixel_mm=0.8, n=512, table=True, study_uid=None, desc="ABD PEL 5mm"):
    yy, xx = np.mgrid[0:n, 0:n]
    c = n / 2
    r_pix = radius_cm * 10 / pixel_mm
    hu = np.full((n, n), -1000, dtype=np.int16)
    hu[(xx - c) ** 2 + (yy - c) ** 2 <= r_pix ** 2] = 0
    if table:
        hu[int(c + r_pix + 15):int(c + r_pix + 25), 40:n - 40] = 200  # separate table, must be ignored
    raw = (hu + 1024).astype(np.uint16)
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    ds.SOPInstanceUID = generate_uid()
    ds.StudyInstanceUID = study_uid or generate_uid()
    ds.SeriesDescription = desc
    ds.Rows = ds.Columns = n
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 0
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.PixelSpacing = [pixel_mm, pixel_mm]
    ds.RescaleSlope, ds.RescaleIntercept = 1, -1024
    ds.PixelData = raw.tobytes()
    return ds


def test_wed_from_image_matches_water_cylinder():
    from dosetrack.ssde import wed_from_dataset

    assert wed_from_dataset(_water_slice(15.0)) == pytest.approx(30.0, abs=0.8)
    assert wed_from_dataset(_water_slice(9.0, table=False)) == pytest.approx(18.0, abs=0.8)


def test_ct_image_sets_study_size(db):
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Study
    from dosetrack.ssde import ingest_ct_image

    pt = dict(id="SSDE2", name="Img^Test", dob=date(1980, 1, 1), sex="M")
    ds = make_ct_rdsr(pt, datetime(2026, 12, 2, 9), DEVICES[3], exam="abdpel", rng=random.Random(6))
    res = ingest_dataset(ds, "test")
    with db.session_scope() as s:
        assert s.get(Study, res.study_id).ssde_max_mgy is None
        status, detail = ingest_ct_image(s, _water_slice(14.0, study_uid=ds.StudyInstanceUID))
        assert status == "stored", detail
    with db.session_scope() as s:
        st = s.get(Study, res.study_id)
        assert st.wed_source == "image-body" and st.wed_cm == pytest.approx(28, abs=0.8)
        assert st.ssde_max_mgy is not None


def test_pacs_fetch_wed_image(db, monkeypatch):
    """Pick the main axial series in a simulated PACS, pull its middle slice with C-GET and measure it."""
    from pynetdicom import AE, evt
    from pynetdicom.sop_class import StudyRootQueryRetrieveInformationModelFind, StudyRootQueryRetrieveInformationModelGet

    from dosetrack.config import get_settings
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Study
    from dosetrack.pacs import fetch_wed_image
    from test_pacs import free_port

    pt = dict(id="SSDE3", name="Pacs^Size", dob=date(1975, 1, 1), sex="F")
    rd = make_ct_rdsr(pt, datetime(2026, 12, 3, 9), DEVICES[3], exam="abdpel", rng=random.Random(7))
    ingest_dataset(rd, "test")
    series_uid, scout_uid = generate_uid(), generate_uid()
    slices = []
    for i in range(5):
        sl = _water_slice(13.0 if i == 2 else 5.0, study_uid=rd.StudyInstanceUID)
        sl.SeriesInstanceUID, sl.InstanceNumber, sl.Modality = series_uid, i + 1, "CT"
        slices.append(sl)
    scout = _water_slice(20.0, study_uid=rd.StudyInstanceUID, desc="Topogram")
    scout.SeriesInstanceUID, scout.InstanceNumber, scout.Modality = scout_uid, 1, "CT"

    def on_find(event):
        q = event.identifier
        if q.QueryRetrieveLevel == "SERIES":
            for uid, desc, n in ((scout_uid, "Topogram", 1), (series_uid, "ABD PEL 5mm", 5)):
                r = Dataset()
                r.QueryRetrieveLevel, r.StudyInstanceUID, r.SeriesInstanceUID = "SERIES", rd.StudyInstanceUID, uid
                r.SeriesDescription, r.NumberOfSeriesRelatedInstances, r.Modality = desc, n, "CT"
                yield 0xFF00, r
        else:
            for sl in slices if q.SeriesInstanceUID == series_uid else [scout]:
                r = Dataset()
                r.QueryRetrieveLevel, r.StudyInstanceUID = "IMAGE", rd.StudyInstanceUID
                r.SeriesInstanceUID, r.SOPInstanceUID, r.InstanceNumber = sl.SeriesInstanceUID, sl.SOPInstanceUID, sl.InstanceNumber
                yield 0xFF00, r

    def on_get(event):
        m = [sl for sl in slices + [scout] if sl.SOPInstanceUID == event.identifier.SOPInstanceUID]
        yield len(m)
        for sl in m:
            yield 0xFF00, sl

    ae = AE(ae_title="FAKEPACS")
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelGet)
    ae.add_supported_context("1.2.840.10008.5.1.4.1.1.2", scu_role=True, scp_role=True)
    port = free_port()
    server = ae.start_server(("127.0.0.1", port), block=False,
                             evt_handlers=[(evt.EVT_C_FIND, on_find), (evt.EVT_C_GET, on_get)])
    try:
        monkeypatch.setenv("DOSETRACK_PACS_HOST", "127.0.0.1")
        monkeypatch.setenv("DOSETRACK_PACS_PORT", str(port))
        monkeypatch.setenv("DOSETRACK_PACS_AE_TITLE", "FAKEPACS")
        monkeypatch.setenv("DOSETRACK_PACS_RETRIEVE", "get")
        get_settings.cache_clear()
        msg = fetch_wed_image(rd.StudyInstanceUID)
    finally:
        server.shutdown()
    assert "diameter 2" in msg, msg  # middle slice (13 cm radius water) was the one measured
    with db.session_scope() as s:
        st = s.scalar(select(Study).where(Study.study_instance_uid == rd.StudyInstanceUID))
        assert st.wed_cm == pytest.approx(26, abs=0.8)


# ----------------------------------------------------------------------------- letters


def _high_dose_study(db):
    from dosetrack.ingest import ingest_dataset

    pt = dict(id="LET1", name="Letter^Robin", dob=date(1955, 5, 5), sex="F", weight=70)
    ds = make_fluoro_rdsr(pt, datetime(2026, 12, 5, 11), DEVICES[0], target_kar_gy=7.0, fluoro_min=60,
                          desc="Hepatic chemoembolization", rng=random.Random(9), n_events=25)
    return ingest_dataset(ds, "test").study_id


def test_all_default_templates_render(db):
    from dosetrack import letters
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import LetterTemplate, Study

    sid = _high_dose_study(db)
    ct = ingest_dataset(make_ct_rdsr(dict(id="LET2", name="Ct^Pat", dob=date(1990, 1, 1), sex="M"),
                                     datetime(2026, 12, 6), DEVICES[4], exam="head", wed_cm=16,
                                     rng=random.Random(3)), "test").study_id
    with db.session_scope() as s:
        tpls = s.scalars(select(LetterTemplate)).all()
        assert len(tpls) == 3
        for study_id in (sid, ct):
            st = s.get(Study, study_id)
            for t in tpls:
                doc = letters.generate(s, t, st, None, "phys")
                assert "Letter" in doc.html or "Ct" in doc.html
        st = s.get(Study, sid)
        patient_doc = letters.render(next(t for t in tpls if t.audience == "patient").body,
                                     letters.build_context(s, st, None, "phys"))
        assert "Robin Letter" in patient_doc and "<svg" not in patient_doc
        phys = letters.render(next(t for t in tpls if t.audience == "physicist").body,
                              letters.build_context(s, st, None, "phys"))
        assert "<svg" in phys and "Estimated peak skin dose" in phys


def test_template_safety():
    from dosetrack import letters

    assert letters.check_template("<p>{{ patient.name }}</p>") is None
    assert letters.check_template("<script>x</script>")
    assert letters.check_template('<img src=x onerror="x">')
    with pytest.raises(letters.TemplateError):
        letters.render("{{ ''.__class__.__mro__ }}", {})
    assert "&lt;b&gt;" in letters.render("{{ v }}", {"v": "<b>"})  # autoescaped


def test_skin_bands():
    from dosetrack.letters import skin_band

    assert skin_band(1.0)["label"] == "Below 2 Gy"
    assert skin_band(4.0)["label"] == "2–5 Gy"
    assert skin_band(16)["label"] == "Above 15 Gy"


# ----------------------------------------------------------------------------- benchmarking


def _peds(db, n_head_1_4=12, n_abd_10_14=4):
    from dosetrack.ingest import ingest_dataset

    rng = random.Random(11)
    when = datetime(2026, 3, 1, 10)
    k = 0
    for years, exam, n in ((3, "head", n_head_1_4), (12, "abdpel", n_abd_10_14), (40, "head", 3)):
        for _ in range(n):
            pt = dict(id=f"PED{k}", name=f"Ped^{k}", dob=(when - timedelta(days=years * 365.25)).date(), sex="F")
            ingest_dataset(make_ct_rdsr(pt, when + timedelta(hours=k), DEVICES[3], exam=exam, rng=rng,
                                        scale=0.5), "test")
            k += 1


def test_leapfrog_report(db):
    from dosetrack import benchmark as B
    from dosetrack.models import RegistryBenchmark, Study

    _peds(db)
    with db.session_scope() as s:
        s.add(RegistryBenchmark(program="leapfrog", exam="head", age_group="1-4", metric="dlp_p75", value=1.0))
    with db.session_scope() as s:
        rep = B.leapfrog_report(s, date(2025, 7, 1), date(2026, 6, 30))
        rows = {(r["exam"], r["age_group"]): r for r in rep["rows"]}
        head = rows[("head", "1-4")]
        assert head["n"] == 12 and head["reportable"]
        dlps = sorted(st.dlp_total_mgycm for st in s.scalars(select(Study)) if st.patient_age_years and
                      st.patient_age_years < 5)
        assert head["p50"] == pytest.approx(np.median(dlps))
        assert head["p25"] <= head["p50"] <= head["p75"]
        assert head["pct_above"] == 100.0 and head["median_over"]
        abd = rows[("abdomen_pelvis", "10-14")]
        assert abd["n"] == 4 and not abd["reportable"]
        assert rep["total"] == 16  # adults are not part of the measure
        out = B.leapfrog_csv(rep)
        assert "fewer than 10" in out and "Routine head,1-4,12,yes" in out


def test_dir_export_is_pseudonymised(db):
    from dosetrack import benchmark as B

    _peds(db, 2, 1)
    with db.session_scope() as s:
        text = B.dir_export_csv(s, date(2026, 1, 1), date(2026, 12, 31), salt="s3cret")
    rows = list(csv.DictReader(io.StringIO(text)))
    assert rows and all(r["ctdivol_mgy"] for r in rows)
    assert "PED0" not in text and "Ped^" not in text
    assert rows[0]["pseudo_patient"] == B.pseudonym("PED0", "s3cret")


def test_facility_comparison(db):
    from dosetrack import benchmark as B

    _peds(db, 2, 1)
    with db.session_scope() as s:
        rows = B.facility_comparison(s, date(2026, 1, 1), date(2026, 12, 31), adults_only=True)
    head = next(r for r in rows if r["protocol"] == "CT Head without contrast")
    assert head["n"] == 3 and head["drl_ctdivol"] == 75
    assert head["facilities"][0]["facility"] == "Demo General Hospital"


# ----------------------------------------------------------------------------- web + upgrade


def test_v03_pages_and_letter_flow(db):
    import re

    from dosetrack.models import Alert, GeneratedDocument
    from test_web import _client, _login

    sid = _high_dose_study(db)
    _peds(db, 3, 1)
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    with db.session_scope() as s:
        aid = s.scalar(select(Alert.id).where(Alert.study_id == sid, Alert.requires_followup.is_(True)))
    for url in (f"/studies/{sid}", f"/alerts/{aid}", "/documents", "/letters/templates", "/letters/templates/1",
                f"/studies/{sid}/documents/new?alert={aid}", "/benchmarks", "/benchmarks?period=3",
                "/benchmarks/facilities", "/benchmarks/dir", "/benchmarks/leapfrog.csv",
                "/benchmarks/leapfrog-exams.csv", "/benchmarks/dir.csv?date_from=2026-01-01"):
        r = c.get(url)
        assert r.status_code == 200, url
    assert "skinmap" in c.get(f"/studies/{sid}").text
    page = c.get(f"/studies/{sid}/documents/new?template=2&alert={aid}").text
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(f"/studies/{sid}/documents", data={"csrf": tok, "template_id": "2", "alert_id": str(aid)},
               follow_redirects=False)
    assert r.status_code == 303
    doc_url = r.headers["location"]
    r = c.post(doc_url, data={"csrf": tok, "action": "finalize", "notes": "Discussed <b>with</b> patient"},
               follow_redirects=False)
    assert r.status_code == 303
    body = c.get(doc_url).text
    assert "&lt;b&gt;with&lt;/b&gt;" in body  # notes are escaped
    with db.session_scope() as s:
        d = s.scalar(select(GeneratedDocument))
        assert d.status == "final" and d.finalized_by == "phys"
    # template editor refuses script
    r = c.post("/letters/templates/new", data={"csrf": tok, "name": "bad", "audience": "patient",
                                               "body": "<script>alert(1)</script>"})
    assert "Not allowed" in r.text


def test_viewer_cannot_create_documents(db):
    from test_web import _login
    from fastapi.testclient import TestClient

    from dosetrack.auth import create_user
    from dosetrack.web.app import create_app

    sid = _high_dose_study(db)
    with db.session_scope() as s:
        create_user(s, "v2", "viewer-pw-12345", "viewer")
    c = TestClient(create_app())
    _login(c, "v2", "viewer-pw-12345")
    assert c.get(f"/studies/{sid}/documents/new").status_code == 403
    assert c.get("/benchmarks/dir.csv").status_code == 403
    assert c.get("/benchmarks").status_code == 200


def test_additive_schema_upgrade(tmp_path):
    from sqlalchemy import create_engine, inspect, text

    from dosetrack.db import Base, add_missing_columns
    import dosetrack.models  # noqa: F401

    eng = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(eng)
    with eng.begin() as conn:  # simulate a v0.2 database: drop a v0.3 column
        conn.execute(text("ALTER TABLE studies DROP COLUMN psd_gy"))
    assert "psd_gy" not in {c["name"] for c in inspect(eng).get_columns("studies")}
    added = add_missing_columns(eng)
    assert "studies.psd_gy" in added
    assert "psd_gy" in {c["name"] for c in inspect(eng).get_columns("studies")}


# ----------------------------------------------------------------------------- skin dose corrections


def test_overrides_change_geometry():
    from dosetrack.skindose import clean_overrides, compute

    e = Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=0, secondary_angle_deg=0, source_isocenter_mm=750)
    base = compute([e], 73)
    prone = compute([e], 73, adj={"orientation": "HFP"})
    assert prone.peak_location.startswith("anterior") and prone.psd_gy == pytest.approx(base.psd_gy)
    # isocenter 4 cm toward the ceiling: the back is now at the reference point -> no inverse-square loss
    up = compute([e], 73, adj={"offset_vertical_cm": -4})
    assert up.psd_gy == pytest.approx(1.3 * 1.06 * 0.8, rel=0.01)
    assert compute([e], 73, adj={"table_transmission": 1.0}).psd_gy == pytest.approx(base.psd_gy / 0.8, rel=0.01)
    lat = Ev(rp_dose_gy=1.0, dap_gycm2=100.0, primary_angle_deg=90, secondary_angle_deg=0, source_isocenter_mm=750)
    assert compute([lat], 73, adj={"orientation": "FFS"}).peak_location.startswith("left lateral")
    assert clean_overrides({"width_cm": "", "thickness_cm": "24", "orientation": "XX"}) == {"thickness_cm": 24.0}
    with pytest.raises(ValueError):
        clean_overrides({"table_transmission": "5"})


def test_skin_correction_web_flow(db):
    import json
    import re

    from dosetrack.models import AuditLog, SkinDoseMap, Study
    from test_web import _client, _login

    sid = _high_dose_study(db)
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    page = c.get(f"/studies/{sid}").text
    assert "Correct patient size" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    with db.session_scope() as s:
        auto = s.get(Study, sid).psd_gy
    r = c.post(f"/studies/{sid}/skindose", data={"csrf": tok, "action": "apply", "thickness_cm": "30",
                                                 "table_transmission": "0.7", "reason": "measured on CT"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == sid))
        assert m.overrides == {"thickness_cm": 30.0, "table_transmission": 0.7}
        assert m.original["psd_gy"] == auto and m.psd_gy != auto
        assert s.get(Study, sid).psd_gy == m.psd_gy and m.adjusted_by == "phys"
        log = s.scalar(select(AuditLog).where(AuditLog.action == "skindose_adjust"))
        d = json.loads(log.detail)
        assert d["before"]["psd_gy"] == auto and d["reason"] == "measured on CT"
    assert "Automatic estimate was" in c.get(f"/studies/{sid}").text
    # a bad value is refused without changing anything
    r = c.post(f"/studies/{sid}/skindose", data={"csrf": tok, "action": "apply", "backscatter": "9"})
    assert "must be between" in r.text
    # corrections survive a recompute, and reset restores the automatic estimate
    from dosetrack import skindose
    with db.session_scope() as s:
        skindose.update_study(s, s.get(Study, sid))
    with db.session_scope() as s:
        assert s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == sid)).overrides
    c.post(f"/studies/{sid}/skindose", data={"csrf": tok, "action": "reset"})
    with db.session_scope() as s:
        m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == sid))
        assert m.overrides is None and m.psd_gy == auto
    # viewers can't correct
    from fastapi.testclient import TestClient
    from dosetrack.web.app import create_app
    v = TestClient(create_app())
    _login(v, "view", "viewer-pw-12345")
    assert "Correct patient size" not in v.get(f"/studies/{sid}").text


# ----------------------------------------------------------------------------- CT organ dose and size corrections


def test_organ_coefficients_follow_published_table():
    from dosetrack.organdose import CTDIW_BODY, CTDIW_HEAD, H, W_T
    from dosetrack.ssde import conversion_factor

    assert CTDIW_BODY == pytest.approx(5.36, abs=0.01) and CTDIW_HEAD == pytest.approx(14.17, abs=0.01)
    # male lung, chest scan: 6.8 mGy/100 mAs (Lee et al. 2011, Table 2) / CTDIw / f(27 cm)
    assert H["M"]["chest"]["lung"] == pytest.approx(6.8 / CTDIW_BODY / conversion_factor(27, "body", False))
    assert sum(W_T.values()) == pytest.approx(1.0)
    # fully irradiated organs receive roughly the SSDE (AAPM Report 246)
    for r, organ in (("chest", "lung"), ("abdpel", "liver"), ("head", "brain")):
        assert 0.6 < H["F"][r][organ] < 1.3


def _ct(db, exam, years=50, sex="F", wed=None, scale=1.0, pid="OD1"):
    from dosetrack.ingest import ingest_dataset

    when = datetime(2026, 12, 8, 10)
    pt = dict(id=pid, name="Organ^Dose", dob=(when - timedelta(days=years * 365.25)).date(), sex=sex)
    return ingest_dataset(make_ct_rdsr(pt, when, DEVICES[4], exam=exam, wed_cm=wed, scale=scale,
                                       rng=random.Random(4)), "test").study_id


def test_organ_dose_abdomen_and_effective_dose(db):
    from dosetrack.models import Study

    sid = _ct(db, "abdpel", wed=27)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        od = st.organ_doses
        assert od["regions"] == ["abdpel"] and od["uncertainty_pct"] == 30
        ssde = sum(e.ssde_mgy for e in st.events if e.ssde_mgy and e.ctdivol_mgy > 1 and not e.is_monitoring)
        from dosetrack.ssde import conversion_factor
        # female liver, abdomen-pelvis: 5.2 mGy/100 mAs / CTDIw 5.36 / f(25 cm reference)
        assert od["organs_mgy"]["liver"] == pytest.approx(ssde * 5.2 / 5.36 / conversion_factor(25, "body", False),
                                                          rel=0.02)
        assert "lung" in od["organs_mgy"] and "brain" not in od["organs_mgy"]
        # ICRP 103 E should be in the same range as the DLP x k estimate (different methods, +/- ~50 %)
        assert 0.5 < st.effective_dose_icrp103_msv / st.effective_dose_msv < 1.6


def test_organ_dose_head_cap_and_child(db):
    from dosetrack.models import Study

    head = _ct(db, "head", wed=16, pid="OD2")
    cap = _ct(db, "cap", wed=28, pid="OD3", sex="M")
    kid_nosize = _ct(db, "abdpel", years=6, scale=0.4, pid="OD4")
    kid = _ct(db, "abdpel", years=6, scale=0.4, wed=17, pid="OD5")
    with db.session_scope() as s:
        h = s.get(Study, head).organ_doses
        assert h["regions"] == ["head"] and max(h["organs_mgy"], key=h["organs_mgy"].get) in ("eye_lens", "eyes")
        c = s.get(Study, cap).organ_doses
        assert c["regions"] == ["chest", "abdpel"] and "testes" in c["organs_mgy"]
        assert s.get(Study, kid_nosize).organ_doses is None
        k = s.get(Study, kid).organ_doses
        assert k["uncertainty_pct"] == 50 and any("Child" in n for n in k["notes"])


def test_ct_size_correction_flow(db):
    import json
    import re

    from dosetrack.models import AuditLog, Study
    from test_web import _client, _login

    sid = _ct(db, "abdpel", wed=30, pid="OD6")
    with db.session_scope() as s:
        st = s.get(Study, sid)
        auto = (st.wed_cm, st.ssde_max_mgy, st.effective_dose_icrp103_msv)
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    page = c.get(f"/studies/{sid}").text
    assert "Organ doses" in page and "Correct patient size" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(f"/studies/{sid}/size", data={"csrf": tok, "action": "apply", "lateral_cm": "30", "ap_cm": "20",
                                             "reason": "measured in PACS"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert st.wed_cm == pytest.approx(24.5, abs=0.05) and st.wed_source == "manual"
        assert st.ssde_max_mgy > auto[1]  # smaller patient -> higher SSDE and organ doses
        assert st.effective_dose_icrp103_msv > auto[2]
        assert st.size_original["wed_cm"] == auto[0]
        d = json.loads(s.scalar(select(AuditLog.detail).where(AuditLog.action == "ct_size_adjust")))
        assert d["reason"] == "measured in PACS" and d["before"]["wed_cm"] == auto[0]
    assert "Patient size corrected" in c.get(f"/studies/{sid}").text
    r = c.post(f"/studies/{sid}/size", data={"csrf": tok, "action": "apply", "lateral_cm": "30"})
    assert "both the lateral" in r.text
    c.post(f"/studies/{sid}/size", data={"csrf": tok, "action": "reset"})
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert (st.wed_cm, st.ssde_max_mgy) == auto[:2] and st.size_overrides is None
        assert st.effective_dose_icrp103_msv == pytest.approx(auto[2])
    assert c.get(f"/api/v1/studies/{sid}").json()["organ_doses"]["regions"] == ["abdpel"]
