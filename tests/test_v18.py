"""v0.18: the patient's topogram and the anatomical phantom behind the scan range."""
import json
import re
from datetime import datetime, timedelta

import numpy as np
import pytest

from dosetrack import anatomy, phantom
from dosetrack.config import get_settings
from dosetrack.organdose import organ_extents
from dosetrack.screenocr import read_png
from test_v08 import _img, _study, axial_offset, frontal_localizer


def _marked(cdir=-1, rdir=1):
    """AP localizer, 1 mm pixels, z 40 to -560, x -200 to 200; bright marker 100 mm below the top at patient x = +120."""
    a = np.full((600, 400), 100)
    a[40:, 100:300] = 1500
    a[90:110, 310:330] = 4000
    ds = _img(a[::1 if cdir < 0 else -1, ::rdir], "1.2.3", ImageType=["ORIGINAL", "PRIMARY", "LOCALIZER"],
              ImageOrientationPatient=[rdir, 0, 0, 0, 0, cdir], PixelSpacing=[1, 1],
              ImagePositionPatient=[-199.5 if rdir > 0 else 199.5, 0, 39.5 if cdir < 0 else -559.5])
    return ds


@pytest.mark.parametrize("cdir,rdir", [(-1, 1), (1, 1), (-1, -1), (1, -1)])
def test_picture_is_head_up_patient_right_on_the_left_whatever_the_scan_direction(cdir, rdir):
    p = anatomy.localizer_picture(_marked(cdir, rdir))
    assert (p["z_top_mm"], p["z_bottom_mm"], p["left_mm"], p["width_mm"]) == (40.0, -560.0, -200.0, 400.0)
    r, c = np.unravel_index(int(p["pixels"][60:140].argmax()), p["pixels"][60:140].shape)
    assert 88 <= r + 60 <= 111 and 308 <= c <= 331


def test_picture_skipped_when_details_are_burned_in_or_geometry_is_missing():
    ds = _marked()
    ds.BurnedInAnnotation = "YES"
    assert anatomy.localizer_picture(ds) is None
    ds = _marked()
    del ds.ImagePositionPatient
    assert anatomy.localizer_picture(ds) is None


def _data(page):
    return json.loads(re.search(r'id="sr-data">(.*?)</script>', page, re.S).group(1))


def test_topogram_kept_served_lined_up_and_expired(db):
    from dosetrack.models import LocalizerImage, Study
    from dosetrack.ssde import ingest_ct_image
    from test_web import _client, _login

    sid, uid = _study(db)
    c = _client(db)
    assert c.get(f"/studies/{sid}/localizer/frontal", follow_redirects=False).status_code == 303  # sign-in needed
    _login(c, "phys", "physicist-pw-123")
    d = _data(c.get(f"/studies/{sid}").text)
    assert d["pictures"] == [] and set(d["phantom"]) == {"frontal", "lateral"}
    with db.session_scope() as s:
        st = s.get(Study, sid)
        for ev in st.events:
            if (ev.ctdivol_mgy or 0) > 1 and not ev.is_monitoring:
                ev.z_top_mm, ev.z_bottom_mm = 100 - 280, 100 - 550
        ingest_ct_image(s, frontal_localizer(uid, vertex_z=100.0))
        ingest_ct_image(s, frontal_localizer(uid, vertex_z=100.0))  # sent twice: still one picture
        ingest_ct_image(s, axial_offset(uid))  # axial slices are never kept
    with db.session_scope() as s:
        assert s.query(LocalizerImage).count() == 1
    d = _data(c.get(f"/studies/{sid}").text)
    pic = d["pictures"][0]
    assert pic["view"] == "frontal" and d["landmark"]
    assert pic["top"] == pytest.approx(-4.0, abs=0.4) and pic["bottom"] == pytest.approx(116, abs=0.5)
    r = c.get(pic["url"])
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and "no-store" in r.headers["cache-control"]
    img = read_png(r.content)
    first = np.where(img.max(1) > 120)[0][0]  # the head starts at 0 cm on the drawn scale
    assert pic["top"] + first * (pic["bottom"] - pic["top"]) / img.shape[0] == pytest.approx(0, abs=0.5)
    assert c.get(f"/studies/{sid}/localizer/lateral").status_code == 404
    with db.session_scope() as s:
        assert anatomy.purge_localizers(s) == 0
        s.query(LocalizerImage).update({"received_at": datetime.now() - timedelta(days=91)})
        assert anatomy.purge_localizers(s) == 1
    with db.session_scope() as s:
        assert s.get(Study, sid).anatomy["confidence"] == "high"  # landmarks outlive the picture


def test_topogram_without_head_is_lined_up_with_the_series(db):
    from dosetrack.models import Study
    from dosetrack.ssde import ingest_ct_image

    sid, uid = _study(db)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        for ev in st.events:
            if (ev.ctdivol_mgy or 0) > 1 and not ev.is_monitoring:
                ev.z_top_mm, ev.z_bottom_mm = -500.0, -770.0
        ds = _marked()
        ds.StudyInstanceUID = uid
        ds.PixelData = np.where(np.frombuffer(ds.PixelData, np.uint16).reshape(600, 400)[300:301] > 200, 1500, 100).repeat(
            600, 0).astype(np.uint16).tobytes()  # trunk only: no head, no shoulders
        ingest_ct_image(s, ds)
        assert st.anatomy["vertex_z_mm"] is None
        main = max((e for e in st.events if not e.is_monitoring), key=lambda e: e.dlp_mgycm or 0)
        assert (anatomy.picture_vertex_z(st) - main.z_top_mm) / 10 == pytest.approx(main.range_start_cm, abs=0.1)


def test_keep_localizers_off(db, monkeypatch):
    from dosetrack.models import LocalizerImage
    from dosetrack.ssde import ingest_ct_image

    monkeypatch.setattr(get_settings(), "keep_localizers", False)
    sid, uid = _study(db)
    with db.session_scope() as s:
        assert "top of head" in ingest_ct_image(s, frontal_localizer(uid))[1]
        assert s.query(LocalizerImage).count() == 0


@pytest.mark.parametrize("sex", ["M", "F"])
def test_phantom_organs_sit_where_the_dose_model_has_them(sex):
    ext = organ_extents(sex)
    for view, meta in phantom.for_display(sex).items():
        img = read_png((phantom.DIR / meta["url"].rsplit("/", 1)[1]).read_bytes())
        assert img.shape[0] / meta["length"] == pytest.approx(img.shape[1] / meta["width"], rel=0.01)
        assert meta["length"] == pytest.approx(176 if sex == "M" else 163, abs=0.5)
        assert img[: int(img.shape[0] * 0.95)].max(1).min() >= 0 and img[8:].max() > 200
        for organ in ("brain", "lung", "heart", "liver", "kidneys", "bladder"):
            y = [float(m) for m in re.findall(r"[ML]-?[\d.]+ (-?[\d.]+)", meta["organs"][organ])]
            centre, half = sum(ext[organ]) / 2, (ext[organ][1] - ext[organ][0]) / 2
            assert abs((min(y) + max(y)) / 2 - centre) < max(3.0, 0.35 * half), (sex, view, organ, min(y), max(y), ext[organ])


def test_phantom_files_are_packaged():
    from pathlib import Path

    cfg = (Path(__file__).parents[1] / "pyproject.toml").read_text()
    assert '"web/static/phantom/*"' in cfg
