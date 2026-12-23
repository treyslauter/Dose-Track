"""v0.10: selectable CT organ dose methods (ICRP reference / Turner 2011 / Duke XCAT)."""

import math
import random
import re
from datetime import date, datetime
from types import SimpleNamespace

from dosetrack.demo import DEVICES, make_ct_rdsr
from dosetrack.organdose_size import SAHBAEE, SAHBAEE_K, TIAN, TURNER, protocol_for

WHEN = datetime(2026, 12, 1, 10)


def _study(exam, born, sex="M", wed=30.0, seed=1):
    from dosetrack.ingest import ingest_dataset

    pt = dict(id=f"OD{seed}", name="Organ^Dose", dob=born, sex=sex)
    return ingest_dataset(make_ct_rdsr(pt, WHEN, DEVICES[3], exam=exam, rng=random.Random(seed), wed_cm=wed),
                          "test").study_id


def test_transcribed_coefficients_match_published_means():
    # Sahbaee 2014 Table II: exp(alpha * d + beta) at the population's mean diameter should be near the published
    # mean h for organs in the scan (alphas are printed to 0.01, so allow 25 %)
    for prot, organs in (("chest", ("lung", "heart", "oesophagus")), ("abdomen", ("liver", "stomach", "pancreas"))):
        for o in organs:
            a, b, rmse, mean, sd = SAHBAEE[prot][o]
            d_at_mean = (math.log(mean) - b) / a
            assert 20 < d_at_mean < 40, (prot, o, d_at_mean)
    assert len(SAHBAEE["chest"]) == 28 and set(SAHBAEE_K) >= {"chest", "abdomen_pelvis", "cap"}
    # Tian 2014 Table 5: abdominal organs in a 15 cm child about 1 x CTDIvol(16 cm)
    a, b, *_ = TIAN["abdomen_pelvis"]["liver"]
    assert 0.8 < math.exp(a * 15 + b) < 1.1
    assert TURNER["kidneys"] == (3.969, -0.0124, 0.99)


def test_protocol_mapping():
    ev = SimpleNamespace(target_region=None, protocol=None)
    assert protocol_for(ev, "CT Abdomen Pelvis w/ contrast") == "abdomen_pelvis"
    assert protocol_for(ev, "CT CHEST W CONTRAST") == "chest"
    assert protocol_for(ev, "CT Chest Abdomen Pelvis") == "cap"
    assert protocol_for(ev, "CT Abdomen w/o") == "abdomen"
    assert protocol_for(ev, "CT Head w/o") == "head"
    assert protocol_for(ev, "Cardiac CTA") == "other"


def test_methods_agree_within_tg246_range_for_abdominal_organs():
    """Fully irradiated abdominal organs, adult ~30 cm: Turner vs Duke abdomen fits within 50 % (AAPM Report 246)."""
    d = 30.0
    for o in ("liver", "stomach", "kidneys", "pancreas", "spleen", "adrenals", "gallbladder"):
        a, b, _ = TURNER[o]
        h_t = a * math.exp(b * math.pi * d)
        al, be, *_ = SAHBAEE["abdomen"][o]
        h_d = math.exp(al * d + be)
        assert abs(h_t - h_d) / ((h_t + h_d) / 2) < 0.5, (o, h_t, h_d)


def test_all_methods_stored_and_default_used(db):
    from dosetrack.models import Study

    sid = _study("abdpel", date(1970, 1, 1))
    cid = _study("chest", date(1966, 1, 1), sex="F", seed=2)
    kid = _study("abdpel", date(2016, 1, 1), sex="F", wed=18, seed=3)
    with db.session_scope() as s:
        st = s.get(Study, sid)
        m = st.organ_doses["methods"]
        assert set(m) == {"icrp-ref", "turner2011", "duke"}
        assert st.organ_doses["selected_method"] == "icrp-ref"
        assert m["turner2011"]["available"] and set(TURNER) <= set(m["turner2011"]["covered_organs"])
        # adult abdomen-pelvis organ fits are not public: Duke not available, but its E (Table III) is shown
        assert not m["duke"]["available"] and "supplementary" in m["duke"]["reason"]
        assert m["duke"]["effective_dose_msv"] > 0
        c = s.get(Study, cid).organ_doses["methods"]
        assert not c["turner2011"]["available"] and c["duke"]["available"]
        assert "water-equivalent" in " ".join(c["duke"]["notes"])  # chest size caveat
        k = s.get(Study, kid).organ_doses["methods"]["duke"]
        assert k["available"] and k["population"].startswith("children")
        # Turner liver = CTDIvol x 3.824 exp(-0.012 * pi * 30) for one series
        t_liver = m["turner2011"]["organs_mgy"]["liver"]
        ser = [e for e in st.events if e.ctdivol_mgy and e.ctdivol_mgy >= 0.5 and not e.is_monitoring]
        expected = sum(e.ctdivol_mgy for e in ser) * 3.824 * math.exp(-0.0120 * math.pi * 30)
        assert abs(t_liver - expected) / expected < 0.02


def test_settings_page_default_and_study_override(db):
    from test_web import _client, _login

    from dosetrack.models import AppSetting, AuditLog, Study

    sid = _study("abdpel", date(1970, 1, 1))
    cid = _study("chest", date(1966, 1, 1), seed=2)
    c = _client(db)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/settings/organ-dose")
    assert r.status_code == 200 and "Turner 2011" in r.text and "Duke" in r.text
    tok = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    r = c.post("/settings/organ-dose", data={"csrf": tok, "method": "turner2011"}, follow_redirects=False)
    assert r.status_code == 303
    from dosetrack.organdose import update_study

    with db.session_scope() as s:
        assert s.get(AppSetting, "organ_dose_method").value == "turner2011"
        for i in (sid, cid):
            update_study(s.get(Study, i))
    with db.session_scope() as s:
        a = s.get(Study, sid).organ_doses
        assert a["selected_method"] == "turner2011"
        assert s.get(Study, sid).effective_dose_icrp103_msv == round(a["methods"]["turner2011"]["effective_dose_msv"], 3)
        ch = s.get(Study, cid).organ_doses
        assert ch["selected_method"] == "icrp-ref" and "not available" in ch["fallback_reason"]
    page = c.get(f"/studies/{sid}").text
    assert "Compare methods" in page and "Turner 2011" in page
    r = c.post(f"/studies/{cid}/organ-method", data={"csrf": tok, "method": "duke"}, follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        st = s.get(Study, cid)
        assert st.organ_dose_method == "duke" and st.organ_doses["selected_method"] == "duke"
        assert s.query(AuditLog).filter(AuditLog.action == "study_organ_method").count() == 1
    from fastapi.testclient import TestClient

    from dosetrack.web.app import create_app

    v = TestClient(create_app())  # a viewer can read the page but not change the default
    _login(v, "view", "viewer-pw-12345")
    page = v.get("/settings/organ-dose").text
    assert "Only physicists can change the default" in page
    vtok = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    assert v.post("/settings/organ-dose", data={"csrf": vtok, "method": "duke"},
                  follow_redirects=False).status_code in (303, 403)
    with db.session_scope() as s:
        assert s.get(AppSetting, "organ_dose_method").value == "turner2011"
