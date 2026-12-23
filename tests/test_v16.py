"""v0.16: dose from CT image headers (no dose report) and dose screens read with physicist templates."""
import datetime
import random

import pytest
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence
from pydicom.uid import generate_uid


def ct_image(study, series, z, ctdi=12.0, kvp=120, t="101500", acq="2", desc="Abdomen 5mm", thick=5.0,
             itype=("ORIGINAL", "PRIMARY", "AXIAL"), station="CT-NOREPORT", pitch=0.984, kernel="B30f"):
    ds = Dataset()
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    ds.SOPInstanceUID = generate_uid()
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study, series
    ds.Modality = "CT"
    ds.PatientID, ds.PatientName, ds.PatientBirthDate, ds.PatientSex = "IMG1", "Test^Header", "19700101", "M"
    ds.StudyDate, ds.StudyTime, ds.AccessionNumber, ds.StudyDescription = "20261218", "101000", "ACCIMG1", "CT ABD PEL W"
    ds.Manufacturer, ds.ManufacturerModelName, ds.StationName = "OldVendor", "Legacy 16", station
    ds.DeviceSerialNumber = "L16-001"
    ds.SeriesDescription, ds.SeriesNumber, ds.AcquisitionNumber = desc, 3, acq
    ds.ImageType = list(itype)
    ds.AcquisitionDate, ds.AcquisitionTime = "20261218", t
    ds.CTDIvol, ds.KVP, ds.XRayTubeCurrent, ds.SpiralPitchFactor = ctdi, kvp, 210, pitch
    ds.SliceThickness, ds.ImagePositionPatient = thick, [-250.0, -250.0, z]
    ds.ConvolutionKernel, ds.FrameOfReferenceUID = kernel, "1.2.3.9"
    ds.TotalCollimationWidth = 19.2
    return ds


def _abd_study(db, with_lung=True):
    from dosetrack import imagedose

    st = generate_uid()
    s1, s2, s3 = generate_uid(), generate_uid(), generate_uid()
    with db.session_scope() as s:
        for z in (-100.0, -500.0):  # soft tissue recon, 400 mm range
            imagedose.add_image(s, ct_image(st, s1, z))
        for z in (-101.0, -499.0):  # lung kernel recon of the same acquisition (1 mm thinner range)
            imagedose.add_image(s, ct_image(st, s2, z, desc="Abdomen lung 1mm", thick=1.0, t="101501", kernel="B70f"))
        for z in (-200.0, -400.0):  # delayed phase: separate acquisition 3 min later, other CTDIvol
            imagedose.add_image(s, ct_image(st, s3, z, ctdi=9.0, t="101800", acq="3", desc="Delayed"))
        imagedose.add_image(s, ct_image(st, generate_uid(), 0.0, ctdi=0.2, desc="Topogram",
                                        itype=("ORIGINAL", "PRIMARY", "LOCALIZER")))
        out = imagedose.finalize(s, st)
    return st, out


def test_image_headers_group_recons_and_estimate_dlp(db):
    from sqlalchemy import select

    from dosetrack.models import Study

    st, out = _abd_study(db)
    assert out.startswith("stored"), out
    with db.session_scope() as s:
        study = s.scalar(select(Study).where(Study.study_instance_uid == st))
        assert study.dose_source == "images"
        evs = sorted(study.events, key=lambda e: e.datetime_started)
        assert len(evs) == 2  # soft tissue + lung grouped; delayed separate; topogram skipped
        assert evs[0].ctdivol_mgy == 12.0 and evs[0].dlp_mgycm == pytest.approx(12.0 * 40.5, rel=0.01)
        assert evs[1].dlp_mgycm == pytest.approx(9.0 * 20.5, rel=0.01)
        assert study.dlp_total_mgycm == pytest.approx(486 + 184.5, rel=0.01)
        assert study.extras["IMG:series_skipped"] == 1.0
        assert evs[0].phantom == "body" and evs[0].extras["IMG:phantom_assumed"].startswith("body")


def test_dose_report_replaces_image_header_values(db):
    from sqlalchemy import select

    from dosetrack import imagedose
    from dosetrack.demo import DEVICES, make_ct_rdsr
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Study

    st, _ = _abd_study(db)
    dev = [d for d in DEVICES if d["station"] == "CT-MAIN-2"][0]
    pat = dict(id="IMG1", name="Test^Header", dob=datetime.date(1970, 1, 1), sex="M")
    ds = make_ct_rdsr(pat, datetime.datetime(2026, 12, 18, 10, 10), dev, exam="abdpel", rng=random.Random(3))
    ds.StudyInstanceUID = st
    with db.session_scope() as s:
        res = ingest_dataset(ds, "test", s)
        assert res.status in ("stored", "merged"), res.detail
    with db.session_scope() as s:
        studies = s.scalars(select(Study).where(Study.study_instance_uid == st)).all()
        assert len(studies) == 1 and studies[0].dose_source in (None, "rdsr")
        assert not any(e.event_uid.startswith("img:") for e in studies[0].events)
        # image headers arriving later do not overwrite the report
        assert "already" in imagedose.finalize(s, st)


# ----------------------------------------------------------------------------- dose screens (OCR)

def sc_dataset(img, study=None, model="Artis Old", mod="XA", desc="Exam Summary Dose", sw="VB10"):
    from pydicom.dataset import FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian

    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID, ds.SOPInstanceUID = "1.2.840.10008.5.1.4.1.1.7", generate_uid()
    ds.file_meta.MediaStorageSOPClassUID, ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPClassUID, ds.SOPInstanceUID
    ds.StudyInstanceUID, ds.SeriesInstanceUID = study or generate_uid(), generate_uid()
    ds.Modality, ds.SeriesDescription, ds.SeriesNumber = mod, desc, 999
    ds.PatientID, ds.PatientName, ds.PatientSex, ds.PatientBirthDate = "SCR1", "Test^Screen", "F", "19650101"
    ds.StudyDate, ds.StudyTime, ds.AccessionNumber = "20261219", "083000", "ACCSCR1"
    ds.StudyDescription = "IR EMBOLIZATION" if mod == "XA" else "CT CHEST"
    ds.Manufacturer, ds.ManufacturerModelName, ds.SoftwareVersions = "OldVendor", model, sw
    ds.StationName, ds.DeviceSerialNumber = "SCREEN-ONLY-1", "SO-1"
    ds.ImageType = ["DERIVED", "SECONDARY", "SCREEN SAVE"]
    ds.Rows, ds.Columns = img.shape
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 8, 8, 7, 0
    ds.PixelData = img.tobytes()
    return ds


needs_ocr = pytest.mark.skipif(
    not __import__("shutil").which("tesseract") or __import__("importlib").util.find_spec("PIL") is None,
    reason="needs tesseract and Pillow")


@needs_ocr
def test_dose_screen_template_read_review_confirm(db):
    from pathlib import Path

    from sqlalchemy import select

    from dosetrack import screenocr
    from dosetrack.fallback import handle_image
    from dosetrack.models import DoseScreen, ScreenTemplate, Study
    from tests.synth_screens import XA_REGIONS, xa_screen

    # 1. first screen of a new layout waits for a template
    with db.session_scope() as s:
        st, msg = handle_image(s, sc_dataset(xa_screen(4567, 123.4)))
        assert "needs a template" in msg
        scr = s.scalar(select(DoseScreen))
        assert scr.status == "needs_template" and Path(scr.image_path).exists() and scr.modality == "XA"
        # 2. physicist draws boxes; saving reads the waiting screen
        tpl = ScreenTemplate(layout_key=scr.layout_key, label="t", modality="XA", regions=XA_REGIONS)
        s.add(tpl)
        s.flush()
        assert screenocr.reread_layout(s, tpl) == 1
        assert scr.status == "read", scr.problems
        study = s.scalar(select(Study).where(Study.study_instance_uid == scr.study_uid))
        assert study.dose_source == "ocr" and study.dose_confirmed_at is None
        assert study.dap_total_gycm2 == pytest.approx(45.67) and study.rp_dose_total_gy == pytest.approx(0.1234)
        assert study.fluoro_time_s == pytest.approx(754)
        # 3. later screens of the same layout are read automatically
        st, msg = handle_image(s, sc_dataset(xa_screen(12034, 2345.6, "45:10")))
        assert "read" in msg and "unconfirmed" in msg
        # 4. a software update moved the values: implausible / unreadable -> review queue
        moved = xa_screen(800, 50.0)
        moved[130:300, 300:800] = 30  # values gone from the boxes
        st, msg = handle_image(s, sc_dataset(moved))
        assert "needs review" in msg
        bad = s.scalars(select(DoseScreen).where(DoseScreen.status == "needs_review")).one()
        # 5. physicist enters / corrects and confirms: values stored, image deleted, template counts a correction
        res = screenocr.confirm(s, bad, {"kap_total": [8.0], "kar_total": [0.05], "fluoro_time": [300]}, "phys")
        assert res["ok"], res
        assert bad.status == "confirmed" and bad.image_path is None
        st2 = s.get(Study, res["study_id"])
        assert st2.dose_confirmed_by == "phys" and st2.dap_total_gycm2 == pytest.approx(8.0)
        assert tpl.corrected == 1 and tpl.reads == 3 and tpl.failed == 1


@needs_ocr
def test_ct_dose_screen_columns_and_total_check(db):
    from sqlalchemy import select

    from dosetrack import screenocr
    from dosetrack.models import ScreenTemplate, Study
    from tests.synth_screens import CT_REGIONS, ct_screen

    img = ct_screen([(2, "Helical", 12.34, 456.78), (3, "Helical", 8.5, 210.25)], 667.0)
    ds = sc_dataset(img, model="Legacy CT", mod="CT", desc="Dose Report")
    with db.session_scope() as s:
        s.add(ScreenTemplate(layout_key=screenocr.layout_key(ds), label="ct", modality="CT", regions=CT_REGIONS))
        s.flush()
        st, msg = screenocr.add_screen(s, ds)
        assert "unconfirmed" in msg, msg
        study = s.scalar(select(Study).where(Study.study_instance_uid == ds.StudyInstanceUID))
        assert study.dlp_total_mgycm == pytest.approx(667.0, rel=1e-3) and len(study.events) == 2
        assert sorted(e.ctdivol_mgy for e in study.events) == [8.5, 12.34]
        # rows that do not add up to the total go to review
        img2 = ct_screen([(2, "Helical", 12.34, 456.78), (3, "Helical", 8.5, 210.25)], 900.0)
        st, msg = screenocr.add_screen(s, sc_dataset(img2, model="Legacy CT", mod="CT", desc="Dose Report"))
        assert "needs review" in msg and "add up" in msg


def test_dose_report_replaces_unconfirmed_screen(db):
    """A real dose report arriving after a screen read replaces the OCR values."""
    from sqlalchemy import select

    from dosetrack.demo import DEVICES, make_fluoro_rdsr
    from dosetrack.ingest import ingest_dataset, ingest_report
    from dosetrack.models import DoseScreen, Study
    from dosetrack.screenocr import build_report

    uid = generate_uid()
    with db.session_scope() as s:
        scr = DoseScreen(sop_instance_uid=generate_uid(), study_uid=uid, modality="XA", layout_key="k", width=1,
                         height=1, header={"PatientID": "R1", "StudyDate": "20261219", "StudyTime": "090000",
                                           "Manufacturer": "X", "ManufacturerModelName": "Y"}, status="read")
        s.add(scr)
        s.flush()
        rep = build_report(scr, [{"field": "kap_total", "values": [5.0]}, {"field": "kar_total", "values": [0.1]}])
        ingest_report(rep, "t", s, "ocr", sop="ocr:x")
    pat = dict(id="R1", name="R^One", dob=datetime.date(1960, 1, 1), sex="F")
    ds = make_fluoro_rdsr(pat, datetime.datetime(2026, 12, 19, 9), DEVICES[2], rng=random.Random(1), target_kar_gy=1.0, fluoro_min=8, desc="ERCP")
    ds.StudyInstanceUID = uid
    with db.session_scope() as s:
        ingest_dataset(ds, "t", s)
    with db.session_scope() as s:
        sts = s.scalars(select(Study).where(Study.study_instance_uid == uid)).all()
        assert len(sts) == 1 and sts[0].dose_source is None
        assert sts[0].rp_dose_total_gy == pytest.approx(1.0, rel=0.2)


@pytest.mark.parametrize("mode", ["get", "move"])
def test_pacs_pulls_image_headers_for_exams_without_report(db, monkeypatch, mode):
    """Hourly PACS query: a CT exam with no SR series gets first/last images pulled and a dose record built."""
    from pynetdicom import AE, evt
    from pynetdicom.sop_class import (StudyRootQueryRetrieveInformationModelFind,
                                      StudyRootQueryRetrieveInformationModelGet,
                                      StudyRootQueryRetrieveInformationModelMove, Verification)
    from sqlalchemy import select

    from dosetrack import fallback, imagedose
    from dosetrack.config import get_settings
    from dosetrack.models import Study
    from dosetrack.screenocr import SC_CLASSES
    from dosetrack.ssde import CT_IMAGE_CLASSES
    from tests.test_pacs import FakePacs, free_port

    class ImagePacs(FakePacs):
        def __init__(self, instances, dest_port):
            self.instances, self.dest_port, self.port = instances, dest_port, free_port()
            ae = AE(ae_title="FAKEPACS")
            for c in (StudyRootQueryRetrieveInformationModelFind, StudyRootQueryRetrieveInformationModelGet,
                      StudyRootQueryRetrieveInformationModelMove, Verification):
                ae.add_supported_context(c)
            for uid in list(CT_IMAGE_CLASSES) + sorted(SC_CLASSES):
                ae.add_supported_context(uid, scu_role=True, scp_role=True)
                ae.add_requested_context(uid)
            self.ae = ae
            self.server = ae.start_server(("127.0.0.1", self.port), block=False, evt_handlers=[
                (evt.EVT_C_FIND, self.on_find), (evt.EVT_C_GET, self.on_get), (evt.EVT_C_MOVE, self.on_move)])

        def on_find(self, event):
            num = {d.SOPInstanceUID: d.InstanceNumber for d in self.instances}
            for st_, r in super().on_find(event):
                if r.get("SOPInstanceUID"):
                    r.InstanceNumber = num[r.SOPInstanceUID]
                yield st_, r

    st = generate_uid()
    s1, s2 = generate_uid(), generate_uid()
    imgs = []
    for z in (-100.0, -300.0, -500.0):  # PACS holds 3 images; DoseTrack only pulls the first and last
        imgs.append(ct_image(st, s1, z))
    for z in (-120.0, -280.0):
        imgs.append(ct_image(st, s2, z, ctdi=6.0, t="102000", acq="5"))
    for i, ds in enumerate(imgs):
        ds.InstanceNumber = i + 1
        from pydicom.dataset import FileMetaDataset
        from pydicom.uid import ExplicitVRLittleEndian

        ds.StudyDate = "20261102"
        ds.file_meta = FileMetaDataset()
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds.file_meta.MediaStorageSOPClassUID, ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPClassUID, ds.SOPInstanceUID
        ds._mods = ["CT"]
    recv = free_port()
    for k, v in {"SCP_PORT": str(recv), "PACS_AE_TITLE": "FAKEPACS", "PACS_HOST": "127.0.0.1",
                 "PACS_RETRIEVE": mode, "FALLBACK_WAIT_HOURS": "0", "SCP_TLS_ENABLED": "false"}.items():
        monkeypatch.setenv("DOSETRACK_" + k, v)
    get_settings.cache_clear()
    pacs = ImagePacs(imgs, recv)
    monkeypatch.setenv("DOSETRACK_PACS_PORT", str(pacs.port))
    get_settings.cache_clear()
    servers = []
    try:
        if mode == "move":
            from dosetrack.scp import start_listeners

            servers = start_listeners()
        from dosetrack.pacs import run_query

        res = run_query(datetime.date(2026, 11, 2), datetime.date(2026, 11, 2), "test")
        assert res.no_report == 1 and res.fallback["done"] == 1, (res, res.errors)
        if mode == "move":
            import time

            time.sleep(1.0)
            with db.session_scope() as s:
                assert imagedose.finalize_due(s, quiet_minutes=0) == 1
        with db.session_scope() as s:
            study = s.scalar(select(Study).where(Study.study_instance_uid == st))
            assert study is not None and study.dose_source == "images"
            assert len(study.events) == 2
            assert study.dlp_total_mgycm == pytest.approx(12 * 40.5 + 6 * 16.5, rel=0.01)
        # the next hourly run does not pull the same exam again
        res2 = run_query(datetime.date(2026, 11, 2), datetime.date(2026, 11, 2), "test")
        assert res2.fallback["studies"] == 0
    finally:
        pacs.stop()
        for sv in servers:
            sv.shutdown()


@needs_ocr
def test_screen_pages_draw_test_save_review_confirm(db):
    import json
    import re

    from sqlalchemy import select

    from dosetrack import screenocr
    from dosetrack.models import DoseScreen, ScreenTemplate, Study
    from tests.synth_screens import XA_REGIONS, xa_screen
    from tests.test_v07 import _login
    from tests.test_v15 import _setup

    c = _setup(db)
    with db.session_scope() as s:
        screenocr.add_screen(s, sc_dataset(xa_screen(4567, 123.4)))
        screenocr.add_screen(s, sc_dataset(xa_screen(2500, 80.0, "05:00")))
        sid = s.scalar(select(DoseScreen.id).order_by(DoseScreen.id))
    # technologists cannot see screens (patient details are burned in)
    _login(c, "tech", "technologist-pw-1")
    assert c.get(f"/screens/{sid}/image").status_code == 403
    c.cookies.clear()
    _login(c, "phys", "physicist-pw-123")
    page = c.get("/system/scanners").text
    assert "Units that send only a dose screen" in page and "Draw template" in page
    assert "Draw a dose screen template" in c.get("/review").text
    html = c.get(f"/screens/{sid}/template").text
    assert 'id="screen-img"' in html
    tok = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    r = c.get(f"/screens/{sid}/image")
    assert r.status_code == 200 and r.content[:4] == b"\x89PNG" and r.headers["cache-control"] == "no-store"
    regs = json.dumps(XA_REGIONS)
    t = c.post(f"/screens/{sid}/test", data={"csrf": tok, "regions": regs, "modality": "XA"}).json()
    assert not t["problems"] and t["readings"][0]["crop"].startswith("data:image/png")
    r = c.post(f"/screens/{sid}/template", data={"csrf": tok, "regions": regs, "modality": "XA", "label": "Old C-arm"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        assert s.scalar(select(ScreenTemplate)).reads == 2
        assert {x.status for x in s.scalars(select(DoseScreen))} == {"read"}
    studies = c.get("/studies").text
    assert "screen, unconfirmed" in studies
    rev = c.get(f"/screens/{sid}").text
    assert "Confirm values" in rev and 'name="val_kap_total"' in rev
    r = c.post(f"/screens/{sid}/confirm", data={"csrf": tok, "val_kap_total": "45.67", "val_kar_total": "0.1234",
                                                "val_fluoro_time": "754"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        scr = s.get(DoseScreen, sid)
        assert scr.status == "confirmed" and scr.image_path is None
        st = s.get(Study, scr.study_id)
        assert st.dose_confirmed_by == "phys"
        sid_study = st.id
    assert "confirmed by phys" in c.get(f"/studies/{sid_study}").text
    assert c.get(f"/screens/{sid}/image").status_code == 404


@needs_ocr
def test_biplane_screen_with_run_angles_gives_skin_map(db):
    from sqlalchemy import select

    from dosetrack import screenocr
    from dosetrack.models import ScreenTemplate, SkinDoseMap, Study
    from tests.synth_screens import BIPLANE_REGIONS, biplane_screen

    img = biplane_screen()
    ds = sc_dataset(img, model="Biplane Old", desc="Exam Summary Dose")
    with db.session_scope() as s:
        s.add(ScreenTemplate(layout_key=screenocr.layout_key(ds), label="bp", modality="XA", regions=BIPLANE_REGIONS))
        s.flush()
        st, msg = screenocr.add_screen(s, ds)
        assert "unconfirmed" in msg, msg
        study = s.scalar(select(Study).where(Study.study_instance_uid == ds.StudyInstanceUID))
        assert study.plane_count == 2
        assert study.rp_dose_total_gy == pytest.approx(0.586) and study.rp_dose_max_plane_gy == pytest.approx(0.426)
        assert study.dap_total_gycm2 == pytest.approx(40.9)
        evs = sorted(study.events, key=lambda e: e.event_uid)
        assert len(evs) == 4
        assert [e.primary_angle_deg for e in evs] == [30, -15, 90, 30]  # LAO +, RAO -
        assert [e.secondary_angle_deg for e in evs] == [20, -10, 0, 20]  # CRA +, CAU -
        assert evs[2].acquisition_plane == "Plane B"
        m = s.scalar(select(SkinDoseMap).where(SkinDoseMap.study_id == study.id))
        assert m is not None and m.psd_gy and m.psd_gy > 0


@needs_ocr
def test_run_angles_without_run_kerma_share_plane_totals_by_dap(db):
    from sqlalchemy import select

    from dosetrack import screenocr
    from dosetrack.models import ScreenTemplate, Study
    from tests.synth_screens import BIPLANE_REGIONS, biplane_screen

    regions = [r for r in BIPLANE_REGIONS if r["field"] != "run_kar"]
    ds = sc_dataset(biplane_screen(), model="Biplane Old 2")
    with db.session_scope() as s:
        s.add(ScreenTemplate(layout_key=screenocr.layout_key(ds), label="bp2", modality="XA", regions=regions))
        s.flush()
        screenocr.add_screen(s, ds)
        study = s.scalar(select(Study).where(Study.study_instance_uid == ds.StudyInstanceUID))
        evs = sorted(study.events, key=lambda e: e.event_uid)
        a = [e for e in evs if e.acquisition_plane == "Plane A"]
        assert sum(e.rp_dose_gy for e in a) == pytest.approx(0.426, rel=1e-4)
        assert a[0].rp_dose_gy == pytest.approx(0.426 * 1520 / 3110, rel=1e-3)
        assert study.extras["OCR:run_kar_method"].startswith("total shared out by each run's DAP")


def test_angle_and_plane_parsing():
    from dosetrack.screenocr import parse_angle, parse_plane

    assert parse_angle("RAO 30", True) == -30 and parse_angle("LAO15", True) == 15 and parse_angle("-12.5", True) == -12.5
    assert parse_angle("CAU 10", False) == -10 and parse_angle("CRA20", False) == 20
    assert parse_angle("CRA 20", True) is None  # CRA/CAU value in the RAO/LAO column
    assert parse_plane("B") == 2 and parse_plane("Frontal") == 1 and parse_plane("X") is None
