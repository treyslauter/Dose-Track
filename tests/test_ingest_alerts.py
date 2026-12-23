import random
from datetime import datetime, timedelta

from sqlalchemy import select

from dosetrack.demo import DEVICES, make_ct_rdsr, make_fluoro_rdsr
from dosetrack.ingest import ingest_dataset
from dosetrack.models import Alert, AlertRule, Study

T0 = datetime(2026, 6, 1, 10)


def pt(i, years=60):
    return dict(id=f"T{i}", name=f"Test^{i}", dob=(T0 - timedelta(days=years * 365.25)).date(), sex="M")


def alert_names(db):
    with db.session_scope() as s:
        return sorted(a.rule.name for a in s.scalars(select(Alert)))


def test_duplicate_ignored(db):
    ds = make_fluoro_rdsr(pt(1), T0, DEVICES[0], target_kar_gy=1, fluoro_min=10, desc="x", rng=random.Random(1))
    assert ingest_dataset(ds, "t").status == "stored"
    assert ingest_dataset(ds, "t").status == "duplicate"


def test_srdl_fires_with_followup(db):
    ds = make_fluoro_rdsr(pt(2), T0, DEVICES[0], target_kar_gy=5.5, fluoro_min=20, desc="emb", rng=random.Random(1))
    ingest_dataset(ds, "t")
    names = alert_names(db)
    assert "Fluoro SRDL: Ka,r ≥ 5 Gy" in names
    assert "Fluoro Ka,r first notification (3 Gy)" in names
    assert not any(n.startswith("Cumulative") for n in names)  # single study: no cumulative alert
    with db.session_scope() as s:
        a = s.scalar(select(Alert).join(AlertRule).where(AlertRule.name == "Fluoro SRDL: Ka,r ≥ 5 Gy"))
        assert a.requires_followup


def test_cumulative_out_of_order(db):
    p = pt(3)
    later = make_fluoro_rdsr(p, T0 + timedelta(days=20), DEVICES[0], target_kar_gy=2.8, fluoro_min=20, desc="a",
                             rng=random.Random(1))
    earlier = make_fluoro_rdsr(p, T0, DEVICES[0], target_kar_gy=2.8, fluoro_min=20, desc="b", rng=random.Random(2))
    ingest_dataset(later, "t")
    assert alert_names(db) == []
    ingest_dataset(earlier, "t")  # arrives late; cumulative must still trigger on the later study
    assert "Cumulative Ka,r ≥ 5 Gy in 60 days" in alert_names(db)


def test_cumulative_window_respected(db):
    p = pt(4)
    for d in (0, 90):
        ingest_dataset(make_fluoro_rdsr(p, T0 + timedelta(days=d), DEVICES[0], target_kar_gy=2.8, fluoro_min=20,
                                        desc="a", rng=random.Random(d)), "t")
    assert "Cumulative Ka,r ≥ 5 Gy in 60 days" not in alert_names(db)


def test_ct_notification_values(db):
    ingest_dataset(make_ct_rdsr(pt(5), T0, DEVICES[3], exam="head", scale=2.5, rng=random.Random(1)), "t")
    ingest_dataset(make_ct_rdsr(pt(6), T0, DEVICES[3], exam="abdpel", scale=1.0, rng=random.Random(1)), "t")
    ingest_dataset(make_ct_rdsr(pt(7, years=4), T0, DEVICES[3], exam="abdpel", scale=2.0, rng=random.Random(3)), "t")
    names = alert_names(db)
    assert "CT adult head CTDIvol > 80 mGy" in names
    assert "CT adult torso CTDIvol > 50 mGy" not in names
    assert "CT pediatric torso (<10 y, 32 cm) CTDIvol > 10 mGy" in names


def test_perfusion_uses_its_own_threshold(db):
    ingest_dataset(make_ct_rdsr(pt(8), T0, DEVICES[4], exam="perfusion", scale=1.0, rng=random.Random(1)), "t")
    names = alert_names(db)
    assert "CT adult head CTDIvol > 80 mGy" not in names  # excluded by protocol regex
    assert "CT brain perfusion CTDIvol > 600 mGy" not in names


def test_split_reports_merge(db):
    """Two partial RDSRs for the same study are merged by Irradiation Event UID."""
    ds = make_fluoro_rdsr(pt(9), T0, DEVICES[0], target_kar_gy=2, fluoro_min=10, desc="x", rng=random.Random(4),
                          n_events=8)
    import copy

    from pydicom.uid import generate_uid

    first = copy.deepcopy(ds)
    first.SOPInstanceUID = generate_uid()
    first.ContentSequence = [i for i in ds.ContentSequence if i.ConceptNameCodeSequence[0].CodeValue != "113706"] + \
        [i for i in ds.ContentSequence if i.ConceptNameCodeSequence[0].CodeValue == "113706"][:3]
    assert ingest_dataset(first, "t").status == "stored"
    assert ingest_dataset(ds, "t").status == "merged"
    with db.session_scope() as s:
        st = s.scalar(select(Study))
        assert st.event_count == 8


def test_non_dose_sr_ignored(db):
    from pydicom.dataset import Dataset

    ds = Dataset()
    ds.SOPInstanceUID = "1.2.3"
    ds.SOPClassUID = "1.2.840.10008.5.1.4.1.1.88.22"
    assert ingest_dataset(ds, "t").status == "ignored"
