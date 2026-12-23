"""v0.8: localizer outline and landmarks, scan-range organ dose, height, centring, physicist editor."""
import math
import random
import re
from datetime import datetime, timedelta

import numpy as np
import pytest
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from dosetrack import anatomy, organdose
from dosetrack.demo import DEVICES, make_ct_rdsr


def _img(arr, study_uid, **kw):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
    ds.SOPInstanceUID = generate_uid()
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = kw.pop("series", generate_uid())
    ds.Rows, ds.Columns = arr.shape
    ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 0
    ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
    ds.PixelData = arr.astype(np.uint16).tobytes()
    for k, v in kw.items():
        setattr(ds, k, v)
    return ds


def frontal_localizer(study_uid, vertex_z=100.0, with_head=True):
    """Synthetic AP localizer, 2 mm pixels, z from vertex_z + 40 mm (air) downward; head, neck, shoulders, trunk."""
    rows, cols, mm = 600, 300, 2.0
    arr = np.full((rows, cols), 100)
    top_z = vertex_z + 40 if with_head else vertex_z - 300
    for r in range(rows):
        z = top_z - r * mm
        d = (vertex_z - z) / 10.0  # cm below vertex
        if d < 0:
            continue
        w = 15 if d < 19 else (11 if d < 24 else (42 if d < 60 else 36))
        half = int(w * 10 / mm / 2)
        arr[r, cols // 2 - half: cols // 2 + half] = 2000
    return _img(arr, study_uid, ImageType=["ORIGINAL", "PRIMARY", "LOCALIZER"], SeriesDescription="Topogram",
                ImageOrientationPatient=[1, 0, 0, 0, 0, -1], ImagePositionPatient=[-300, 0, top_z],
                PixelSpacing=[mm, mm], PatientPosition="HFS")


def axial_offset(study_uid, down_cm=3.0, z=-400.0):
    n, mm = 256, 2.0
    yy, xx = np.mgrid[0:n, 0:n]
    # patient coords: x = -256 + col*2, y = -256 + row*2 ; centre the cylinder at y = +down (posterior = lower)
    cy = (down_cm * 10 + 256) / mm
    hu = np.full((n, n), -1000)
    hu[(xx - n / 2) ** 2 + (yy - cy) ** 2 <= (150 / mm) ** 2] = 0
    return _img(hu + 1024, study_uid, SeriesDescription="ABD 5mm", ImageType=["ORIGINAL", "PRIMARY", "AXIAL"],
                ImageOrientationPatient=[1, 0, 0, 0, 1, 0], ImagePositionPatient=[-256, -256, z],
                PixelSpacing=[mm, mm], RescaleSlope=1, RescaleIntercept=-1024, PatientPosition="HFS")


def test_localizer_vertex_shoulders_and_profile():
    loc = anatomy.analyze_localizer(frontal_localizer("1.2.3", vertex_z=100.0))
    assert loc["view"] == "frontal"
    assert loc["vertex_z_mm"] == pytest.approx(100.0, abs=3)
    assert loc["shoulder_z_mm"] == pytest.approx(100 - 240, abs=12)
    no_head = anatomy.analyze_localizer(frontal_localizer("1.2.3", vertex_z=100.0, with_head=False))
    assert no_head["vertex_z_mm"] is None


def test_z_model_reproduces_lee_at_reference_ranges():
    for sx in ("M", "F"):
        for organ in ("lung", "liver", "kidneys", "brain", "colon", "thyroid"):
            ref = [organdose.H[sx][r].get(organ) for r in organdose.REGIONS]
            i = max(range(3), key=lambda k: ref[k] or 0)
            a, b = organdose.LEE_RANGES[sx][organdose.REGIONS[i]]
            got = organdose.z_organ_doses(a, b, 1.0, sx).get(organ, 0)
            assert got == pytest.approx(ref[i], rel=0.10), (sx, organ)


def test_partial_range_and_height_move_organ_dose():
    full = organdose.z_organ_doses(27, 54, 10.0, "M")
    upper = organdose.z_organ_doses(27, 42, 10.0, "M")
    assert upper["liver"] < 0.3 * full["liver"] and upper["lung"] > 0.4 * full["lung"]
    # a taller patient: the same absolute range sits higher on the body, so less liver
    tall = organdose.z_organ_doses(27, 54, 10.0, "M", hs=200 / 176)
    assert tall["liver"] < full["liver"]


def test_centering_measured_and_factor():
    c = anatomy.centering_from_dataset(axial_offset("1.2.3", down_cm=3.0))
    assert c["vertical_cm"] == pytest.approx(3.0, abs=0.3) and abs(c["lateral_cm"]) < 0.3
    assert anatomy.miscentering_factor(0) == 1.0
    assert anatomy.miscentering_factor(3) == pytest.approx(1.15)
    assert anatomy.miscentering_factor(-6) == pytest.approx(1.45)
    assert anatomy.miscentering_factor(9) == pytest.approx(1.45)


def _study(db, pid="Z1", sex="M"):
    from dosetrack.ingest import ingest_dataset

    when = datetime(2026, 12, 8, 10)
    pt = dict(id=pid, name="Scan^Range", dob=(when - timedelta(days=50 * 365.25)).date(), sex=sex)
    ds = make_ct_rdsr(pt, when, DEVICES[4], exam="chest", wed_cm=30, rng=random.Random(4))
    return ingest_dataset(ds, "test").study_id, ds.StudyInstanceUID


def test_scan_range_from_rdsr_and_localizer_then_physicist_edit(db):
    from dosetrack.models import Study
    from dosetrack.ssde import ingest_ct_image
    from test_web import _client, _login

    sid, uid = _study(db)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        e_region = st.effective_dose_icrp103_msv
        for ev in st.events:  # chest scanned from 28 to 55 cm below a vertex at z = 100 mm
            if (ev.ctdivol_mgy or 0) > 1 and not ev.is_monitoring:
                ev.z_top_mm, ev.z_bottom_mm = 100 - 280, 100 - 550
        status, msg = ingest_ct_image(s, frontal_localizer(uid, vertex_z=100.0))
        assert status == "stored" and "top of head" in msg
        status, msg = ingest_ct_image(s, axial_offset(uid, down_cm=4.0))
        assert status == "stored"
    with db.session_scope() as s:
        st = s.get(Study, sid)
        assert st.anatomy["confidence"] == "high" and st.anatomy["measured_events"]
        main = max((e for e in st.events if not e.is_monitoring), key=lambda e: e.dlp_mgycm or 0)
        assert (main.range_start_cm, main.range_end_cm) == (28.0, 55.0)
        od = st.organ_doses
        assert od["method"] == organdose.METHOD_Z and any("off isocentre" in n for n in od["notes"])
        assert st.centering["vertical_cm"] == pytest.approx(4.0, abs=0.3)
        assert anatomy.centering_flag(st) == "warning"
        assert e_region and st.effective_dose_icrp103_msv
        main_id, breast = main.id, od["organs_mgy"]["breast"]
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    page = c.get(f"/studies/{sid}").text
    assert "Scan range on the patient" in page and "below isocentre" in page
    tok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    r = c.post(f"/studies/{sid}/scan-range", data={"csrf": tok, "action": "apply", f"start_{main_id}": "40",
                                                  f"end_{main_id}": "55", "reason": "lung bases only"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        st = s.get(Study, sid)
        main = s.get(type(st.events[0]), main_id)
        assert (main.range_start_cm, main.range_end_cm) == (40.0, 55.0)
        assert (main.range_start_auto_cm, main.range_end_auto_cm) == (28.0, 55.0)
        assert st.anatomy["manual"] and st.anatomy["log"][-1]["reason"] == "lung bases only"
        assert st.organ_doses["organs_mgy"].get("thyroid", 0) < 0.2 * breast
    r = c.post(f"/studies/{sid}/scan-range", data={"csrf": tok, "action": "restore"}, follow_redirects=False)
    with db.session_scope() as s:
        main = s.get(type(s.get(Study, sid).events[0]), main_id)
        assert (main.range_start_cm, main.range_end_cm) == (28.0, 55.0)
        assert len(s.get(Study, sid).anatomy["log"]) == 2


def test_height_override_scales_positions(db):
    from dosetrack.models import Study
    from dosetrack import ssde

    sid, _ = _study(db, pid="Z2")
    with db.session_scope() as s:
        st = s.get(Study, sid)
        ssde.apply_size_overrides(st, ssde.clean_size_overrides({"height_cm": "190"}))
        organdose.update_study(st)
        assert st.patient_height_m == pytest.approx(1.9) and st.height_source == "manual"
        assert st.anatomy["height_scale"] == pytest.approx(190 / 176, abs=0.001)
