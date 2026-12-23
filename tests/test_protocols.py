import random
from datetime import datetime

import pytest
from sqlalchemy import select

from dosetrack.demo import DEVICES, make_ct_rdsr
from dosetrack.ingest import ingest_dataset
from dosetrack.models import ProtocolMapping, Study
from dosetrack.protocols import normalize

SAME_EXAM = ["CT ABD/PEL W/O", "Abdomen^AbdPel_WO (Adult)", "CT ABDOMEN PELVIS WITHOUT CONTRAST",
             "ABD PELVIS NON CON", "ct abd pel wo"]


def test_spelling_variants_share_one_key():
    assert len({normalize(x) for x in SAME_EXAM}) == 1
    assert normalize("CT PERFUSION BRAIN") == normalize("Brain perfusion")
    assert normalize("CT ABD PEL W WO") != normalize("CT ABD PEL W/O")


@pytest.mark.parametrize("raw,expected", [
    ("CT ABD/PEL W/O", "CT Abdomen and pelvis without contrast"),
    ("CT A/P W CONTRAST", "CT Abdomen and pelvis with contrast"),
    ("CT ABD PEL W WO", "CT Abdomen and pelvis without and with contrast"),
    ("CT Head w/o contrast", "CT Head without contrast"),
    ("CTA HEAD AND NECK", "CTA Head and Neck"),
    ("CT Brain Perfusion", "CT Brain perfusion"),
    ("C-SPINE W/O", "CT Cervical spine without contrast"),
])
def test_ct_matching(db, raw, expected):
    from dosetrack.protocols import best_match
    with db.session_scope() as s:
        std, sc = best_match(s, "CT", normalize(raw))
        assert std.name == expected and sc >= 0.85


@pytest.mark.parametrize("raw,expected", [
    ("PTCA/STENT", "Percutaneous coronary intervention (PCI)"), ("LEFT HEART CATH", "Coronary angiography (diagnostic)"),
    ("TACE LIVER", "Hepatic chemoembolization (TACE)"), ("UFE", "Uterine fibroid embolization"),
    ("CEREBRAL ANEURYSM COILING", "Neuro embolization (aneurysm / AVM)"), ("ESOPHAGRAM", "Barium swallow / esophagram"),
])
def test_fluoro_matching(db, raw, expected):
    from dosetrack.protocols import best_match
    with db.session_scope() as s:
        assert best_match(s, "XA", normalize(raw))[0].name == expected


def test_unknown_contrast_needs_review_and_qa_unmapped(db):
    pt = dict(id="P", name="P^P", dob=datetime(1970, 1, 1).date(), sex="M")
    for desc in ("CT Chest Abdomen Pelvis", "QA PHANTOM DAILY"):
        ingest_dataset(make_ct_rdsr(pt, datetime(2026, 1, 1), DEVICES[3], exam="cap", desc=desc,
                                    rng=random.Random(1)), "t")
    with db.session_scope() as s:
        m = {x.variants[0]: x for x in s.scalars(select(ProtocolMapping))}
        assert m["CT Chest Abdomen Pelvis"].status == "suggested"
        assert m["QA PHANTOM DAILY"].status == "unmapped"


def test_two_scanners_roll_up_and_approval_regroups(db):
    from dosetrack.models import StandardProtocol
    from dosetrack.queries import protocol_stats
    pt = dict(id="P2", name="P^Q", dob=datetime(1970, 1, 1).date(), sex="M")
    for i, (dev, desc) in enumerate([(DEVICES[3], "CT ABD/PEL W/O"), (DEVICES[4], "Abdomen^AbdPel_WO (Adult)"),
                                     (DEVICES[4], "Abdomen^AbdPel_NC"), (DEVICES[3], "ABDOMEN PELVIS C")]):
        ingest_dataset(make_ct_rdsr(pt, datetime(2026, 1, 1 + i), dev, exam="abdpel", desc=desc,
                                    rng=random.Random(i)), "t")
    with db.session_scope() as s:
        rows = protocol_stats(s, "CT")
        top = next(r for r in rows if r["protocol"] == "CT Abdomen and pelvis without contrast")
        assert top["n"] == 3 and len(top["devices"]) == 2
        # a physicist maps the ambiguous Siemens-style name by hand
        amb = s.scalar(select(ProtocolMapping).where(ProtocolMapping.normalized == normalize("ABDOMEN PELVIS C")))
        assert amb.status != "auto"
        sp = s.scalar(select(StandardProtocol).where(StandardProtocol.name == "CT Abdomen and pelvis with contrast"))
        amb.standard_protocol_id, amb.status = sp.id, "approved"
    with db.session_scope() as s:
        st = s.scalar(select(Study).where(Study.study_description == "ABDOMEN PELVIS C"))
        assert st.standard_protocol.name == "CT Abdomen and pelvis with contrast"


def test_protocol_specific_alert_rule(db):
    from dosetrack.models import Alert, AlertRule, StandardProtocol
    with db.session_scope() as s:
        sp = s.scalar(select(StandardProtocol).where(StandardProtocol.name == "CT Head without contrast"))
        s.add(AlertRule(name="Local head DLP", modality="CT", scope="study", metric="dlp_mgycm", threshold=100,
                        severity="notice", standard_protocol_id=sp.id))
    pt = dict(id="P3", name="P^R", dob=datetime(1970, 1, 1).date(), sex="M")
    ingest_dataset(make_ct_rdsr(pt, datetime(2026, 1, 1), DEVICES[3], exam="head", desc="HEAD W/O",
                                rng=random.Random(1)), "t")
    ingest_dataset(make_ct_rdsr(pt, datetime(2026, 1, 2), DEVICES[3], exam="chest", desc="CHEST W/O",
                                rng=random.Random(1)), "t")
    with db.session_scope() as s:
        hits = [a.study.study_description for a in s.scalars(select(Alert).join(AlertRule)
                                                              .where(AlertRule.name == "Local head DLP"))]
        assert hits == ["HEAD W/O"]
