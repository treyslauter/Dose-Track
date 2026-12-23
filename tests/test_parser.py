import random
from datetime import datetime

import pytest

from conftest import sample_files
from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
from dosetrack.rdsr import parse_dataset, parse_file
from dosetrack.rdsr.parser import NotADoseReport, parse_age

PT = dict(id="P1", name="Test^Pat", dob=datetime(1960, 5, 1).date(), sex="F")


def test_fluoro_roundtrip():
    ds = make_fluoro_rdsr(PT, datetime(2026, 1, 2, 9), DEVICES[0], target_kar_gy=2.5, fluoro_min=30,
                          desc="PCI", rng=random.Random(1), n_events=10)
    r = parse_dataset(ds)
    assert r.kind == "projection" and r.modality == "XA"
    assert r.rp_dose_total_gy == pytest.approx(2.5, rel=1e-3)
    assert r.rp_dose_total_gy == pytest.approx(sum(e.rp_dose_gy for e in r.events), rel=1e-3)
    assert r.fluoro_time_s == pytest.approx(sum(e.irradiation_duration_s for e in r.events if e.is_fluoro), rel=1e-3)
    assert len(r.events) == 10 and r.patient_id == "P1"
    assert r.age_years == 65


def test_ct_roundtrip():
    ds = make_ct_rdsr(PT, datetime(2026, 1, 2, 9), DEVICES[3], exam="head", rng=random.Random(2))
    r = parse_dataset(ds)
    assert r.kind == "ct" and r.modality == "CT"
    assert len(r.events) == 2
    assert {e.phantom for e in r.events} == {"head"}
    assert r.dlp_total_mgycm == pytest.approx(sum(e.dlp_mgycm for e in r.events), rel=1e-3)


@pytest.mark.parametrize("s,years", [("045Y", 45), ("006M", 0.5), ("052W", 52 / 52.18), (None, None)])
def test_age(s, years):
    assert parse_age(s) == (pytest.approx(years) if years is not None else None)


@pytest.mark.skipif(not sample_files, reason="set DOSETRACK_SAMPLES to a folder of vendor RDSRs")
@pytest.mark.parametrize("path", sample_files, ids=lambda p: p.name)
def test_vendor_samples(path):
    if path.name.startswith("MG"):
        with pytest.raises(NotADoseReport):  # mammography is not tracked (v0.15 fix: was read as radiography)
            parse_file(path)
        return
    r = parse_file(path)
    assert r.events, "no irradiation events parsed"
    if "noDAP" in path.name:  # a radiography unit that sends no dose values at all
        assert r.dap_total_gycm2 is None
        return
    if r.kind == "ct":
        assert r.dlp_total_mgycm and r.dlp_total_mgycm > 0
    else:
        assert r.rp_dose_total_gy is not None or r.dap_total_gycm2 is not None
        ev_sum = sum(e.rp_dose_gy or 0 for e in r.events)
        if r.rp_dose_total_gy and ev_sum:
            assert ev_sum == pytest.approx(r.rp_dose_total_gy, rel=0.05, abs=1e-4)  # vendors round tiny totals
