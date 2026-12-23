"""v0.14: one-tap reasons, technologist scorecard, review queue, skin follow-up, reports, protocol change workflow,
physics surveys, sites."""

import hashlib
import io
import json
import random
import re
import zipfile
from datetime import date, datetime, timedelta

from fastapi.testclient import TestClient

from tests.test_v07 import _login, _tech_setup


def _csrf(c, path="/"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def _ct_population(db, n=30, days=60, seed=3, operator="SMITH^JANE", other="DOE^JOHN", repeats_every=5):
    from dosetrack.demo import DEVICES, make_ct_rdsr
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Study

    rng = random.Random(seed)
    now = datetime.now()
    for i in range(n):
        when = now - timedelta(days=rng.uniform(0.2, days))
        pt = dict(id=f"P{i}", name=f"Pt^{i}", dob=date(1960, 1, 1), sex="F" if i % 2 else "M")
        ds = make_ct_rdsr(pt, when, DEVICES[3 + i % 2], exam="abdpel" if i % 3 else "head",
                          repeats=2 if i % repeats_every == 0 else 1, rng=rng)
        ingest_dataset(ds, "test")
    with db.session_scope() as s:
        for k, st in enumerate(s.query(Study).filter(Study.modality == "CT").order_by(Study.id)):
            st.operator = operator if k % 2 == 0 else other
            st.centering = {"vertical_cm": (0.5 if k % 4 else 3.5), "lateral_cm": 0.2, "radial_cm": (0.5 if k % 4 else 3.5)}


def test_one_tap_reasons_suggest_and_save(db, tmp_path):
    from dosetrack import tech
    from dosetrack.models import Alert

    c = _tech_setup(db, tmp_path)  # fluoro exam with Ka,r 6 Gy
    with db.session_scope() as s:
        a = s.query(Alert).filter(Alert.group_id.is_(None)).first()
        order = tech.suggest_reasons(s, a, "tech")
        assert order[0] == "complex_procedure" and order[-1] == "other"
        assert not set(order) & tech.CT_ONLY  # CT-only reasons are not offered for fluoroscopy
        aid = a.id
    _login(c, "tech", "technologist-pw-1")
    page = c.get("/tech").text
    assert 'class="onetap"' in page and "<kbd>1</kbd>" in page and "Complex case" in page
    tok = _csrf(c, "/tech")
    # "Other" without a note is refused with a message, not an error page
    r = c.post(f"/alerts/{aid}/reason", data={"csrf": tok, "reason_code": "other", "reason_text": "", "next": "/tech"},
               follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    r = c.post(f"/alerts/{aid}/reason", data={"csrf": tok, "reason_code": "physician_request", "next": "/tech"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        assert s.get(Alert, aid).reason_code == "physician_request"
        # one tap covers the whole problem: the related alerts on the exam get the same reason
        assert all(x.reason_code == "physician_request" for x in s.query(Alert).filter(Alert.group_id == aid))


def test_scorecard_matching_metrics_and_privacy(db, tmp_path):
    from dosetrack import scorecard as SC
    from dosetrack.auth import create_user
    from dosetrack.models import User

    c = _tech_setup(db, tmp_path)
    _ct_population(db, n=40, days=14)
    with db.session_scope() as s:
        create_user(s, "jsmith", "technologist-pw-2", "technologist")
        u = s.query(User).filter_by(username="jsmith").one()
        u.full_name = "Jane Smith"
        assert SC.matches(u, "SMITH^JANE") and SC.matches(u, "Jane  Smith") and not SC.matches(u, "DOE^JOHN")
        card = SC.scorecard(s, user=u, week=date.today() - timedelta(days=7))  # last full week (today may be a Monday)
        assert card["matched"] and card["me"]["exams"] > 0
        assert card["dept"]["exams"] >= card["me"]["exams"]
        assert card["me"]["centering_pct"] is None or 0 <= card["me"]["centering_pct"] <= 100
        assert len(card["trend"]) == SC.WEEKS
    _login(c, "jsmith", "technologist-pw-2")
    r = c.get(f"/scorecard?week={date.today()}")
    assert r.status_code == 200 and "What went well" in r.text and "One thing to try" in r.text
    assert "Week starting (date)" in r.text
    # a technologist can't open someone else's card: the operator parameter is ignored
    r = c.get("/scorecard?operator=DOE%5EJOHN")
    assert "DOE^JOHN" not in r.text.split("<h1>")[1].split("</h1>")[0]
    # physicists get the alphabetical team list (no ranking) and can open a card
    c2 = TestClient(c.app)
    _login(c2, "phys", "physicist-pw-123")
    r = c2.get("/scorecard")
    assert "DOE^JOHN" in r.text and "SMITH^JANE" in r.text and r.text.index("DOE^JOHN") < r.text.index("SMITH^JANE")
    assert c2.get("/scorecard?operator=DOE%5EJOHN").status_code == 200


def test_has_repeat_skips_phases():
    from types import SimpleNamespace as NS

    from dosetrack.scorecard import has_repeat

    ev = lambda name: NS(is_monitoring=False, ctdivol_mgy=10, ct_acquisition_type="Spiral Acquisition", protocol=name)
    st = NS(modality="CT", standard_protocol=None, events=[ev("Abdomen"), ev("Abdomen")])
    assert has_repeat(st)
    st.events = [ev("Abdomen arterial"), ev("Abdomen venous")]
    assert not has_repeat(st)
    st.events = [ev("Abdomen"), ev("Abdomen")]
    st.standard_protocol = NS(contrast="with_without", tags=[])
    assert not has_repeat(st)


def test_review_queue_and_skin_followup(db, tmp_path):
    from dosetrack import followup as FU
    from dosetrack.models import Alert, SkinFollowup

    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/review")
    assert r.status_code == 200 and "P1" in r.text and "Skin follow-up" in r.text and "Keyboard shortcuts" in r.text
    with db.session_scope() as s:
        lead = s.query(Alert).filter(Alert.group_id.is_(None)).first()
        fa = s.query(Alert).filter(Alert.requires_followup.is_(True)).first()
        lid, fid_alert = lead.id, fa.id
    tok = _csrf(c, "/review")
    # start the follow-up template from the queue
    r = c.post(f"/alerts/{fid_alert}/followup", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/followups/")
    fid = int(r.headers["location"].rsplit("/", 1)[1])
    page = c.get(f"/followups/{fid}").text
    assert "Plan" in page and "Phone the patient" in page and "Ka,r" in page
    # completing needs every step and a finding
    r = c.post(f"/followups/{fid}", data={"csrf": tok, "complete": "1"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    with db.session_scope() as s:
        f = s.get(SkinFollowup, fid)
        n = len(f.plan)
    data = {"csrf": tok, "contact_method": "phone", "contact_result": "reached", "finding": "none", "complete": "1"}
    data.update({f"done_{i}": "yes" for i in range(n)})
    c.post(f"/followups/{fid}", data=data)
    with db.session_scope() as s:
        f = s.get(SkinFollowup, fid)
        assert f.status == "complete" and f.alert.followup_completed and len(f.contacts) == 1
    # close an alert from the queue with an outcome
    r = c.post(f"/review/alert/{lid}", data={"csrf": tok, "outcome": "appropriate", "next_key": ""},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        assert s.get(Alert, lid).status == "acknowledged" and s.get(Alert, lid).outcome == "appropriate"
    # plan grows with dose
    assert len(FU.plan_for(16, None, date.today())) > len(FU.plan_for(4, None, date.today()))
    # technologists can't open the queue
    c2 = TestClient(c.app)
    _login(c2, "tech", "technologist-pw-1")
    assert c2.get("/review").status_code == 403


def test_reports_generate_sign_freeze_and_drl(db, tmp_path):
    from dosetrack import reports as RP
    from dosetrack.models import PhysicsReport, StandardProtocol

    c = _tech_setup(db, tmp_path)
    _ct_population(db, n=40, days=40)
    period = date.today().strftime("%Y-%m")
    with db.session_scope() as s:
        rep = RP.generate(s, "monthly", period, "", "test")
        assert rep.data["exams"] > 0 and rep.data["checklist"] and rep.status == "draft"
        assert any(e["kind"] == "fluoro" for e in rep.data["significant"])  # Ka,r 6 Gy exam
        rid = rep.id
        # annual with DRL suggestions
        ann = RP.generate(s, "annual", str(date.today().year), "", "test")
        ups = ann.data["drl_updates"]
        aid = ann.id
    _login(c, "phys", "physicist-pw-123")
    page = c.get(f"/reports/{rid}").text
    assert "Ready to sign" in page and "Significant dose events" in page and "Exams (count)" in page
    assert "Week starting (date)" in page and "Pt^" not in page  # no patient names in reports
    tok = _csrf(c, f"/reports/{rid}")
    r = c.post(f"/reports/{rid}", data={"csrf": tok, "action": "sign", "signer": "wrong", "confirm": "1"},
               follow_redirects=False)
    assert "msg=" in r.headers["location"]
    c.post(f"/reports/{rid}", data={"csrf": tok, "action": "comments", "comments": "No concerns this month."})
    c.post(f"/reports/{rid}", data={"csrf": tok, "action": "sign", "signer": "phys", "confirm": "1"})
    with db.session_scope() as s:
        rep = s.get(PhysicsReport, rid)
        assert rep.status == "signed" and rep.sha256 == hashlib.sha256(rep.html.encode()).hexdigest()
        assert "No concerns this month." in rep.html and "Signed" in rep.html
    r = c.post(f"/reports/{rid}", data={"csrf": tok, "action": "comments", "comments": "changed"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]  # a signed report is frozen
    assert c.get(f"/reports/{rid}/download").status_code == 200
    assert all(u["kind"] in ("drl", "typical") for u in ups)
    if ups:
        u = ups[0]
        c.post("/reports/drl-apply", data={"csrf": tok, "rid": aid, "sp_id": u["sp_id"], "field": u["field"],
                                           "value": u["proposed"]})
        with db.session_scope() as s:
            sp = s.get(StandardProtocol, u["sp_id"])
            assert abs(getattr(sp, u["field"]) - u["proposed"]) < 1e-6 and "ICRP 135" in sp.drl_source
    # scheduler: previous month and year drafted once
    with db.session_scope() as s:
        made = RP.due_drafts(s, today=date(2028, 1, 20))
        assert {(m.kind, m.period) for m in made} == {("monthly", "2027-12"), ("annual", "2027")}
        assert RP.due_drafts(s, today=date(2028, 1, 20)) == []
        assert RP.due_drafts(s, today=date(2028, 2, 1)) == []  # before the report day


def test_protocol_change_workflow(db, tmp_path):
    from dosetrack import proposals as PP
    from dosetrack.models import ProtocolChange, ProtocolProposal, StandardProtocol

    c = _tech_setup(db, tmp_path)
    _ct_population(db, n=40, days=50)
    with db.session_scope() as s:
        sp = s.query(StandardProtocol).filter(StandardProtocol.modality == "CT", StandardProtocol.name == "CT Abdomen and pelvis with contrast").first()
        spid = sp.id
    _login(c, "phys", "physicist-pw-123")
    tok = _csrf(c, "/protocol-changes")
    r = c.post("/protocol-changes/save", data={"csrf": tok, "title": "Abdomen 120 to 100 kVp", "standard_protocol_id": spid,
                                               "kvp": "100", "mas_pct": "130", "tcm": "average", "length_cm": "45",
                                               "window_days": "20", "min_after": "3", "submit": "1"},
               follow_redirects=False)
    assert r.status_code == 303
    pid = int(r.headers["location"].split("/")[2].split("?")[0])
    with db.session_scope() as s:
        p = s.get(ProtocolProposal, pid)
        assert p.status == "submitted" and p.predicted["change_pct"]["ctdivol_mgy"] is not None
    c.post(f"/protocol-changes/{pid}/action", data={"csrf": tok, "action": "approve", "comment": "ok"})
    on = (date.today() - timedelta(days=25)).isoformat()
    c.post(f"/protocol-changes/{pid}/action", data={"csrf": tok, "action": "implement", "on": on})
    with db.session_scope() as s:
        p = s.get(ProtocolProposal, pid)
        assert p.approvals[0]["self"] is True  # same physicist proposed and approved
        assert p.change_id and s.get(ProtocolChange, p.change_id).changed_on.isoformat() == on
        assert p.comparison and p.comparison["n_before"] + p.comparison["n_after"] > 0
        assert p.status in ("implemented", "verified")
    page = c.get(f"/protocol-changes/{pid}").text
    assert "Before and after" in page and "Days from go-live (days)" in page
    # reject needs a reason
    with db.session_scope() as s:
        p2 = ProtocolProposal(title="x", proposed_by="phys", status="submitted", log=[], approvals=[])
        s.add(p2)
        s.flush()
        try:
            PP.decide(p2, "phys", "physicist", "reject", "")
            assert False
        except ValueError:
            pass


def test_mann_whitney():
    from dosetrack.proposals import mann_whitney_p

    a = [10, 11, 12, 13, 14, 15, 16, 17]
    assert mann_whitney_p(a, [x + 10 for x in a]) < 0.01
    assert mann_whitney_p(a, a) > 0.9
    assert mann_whitney_p([1, 2], [3, 4]) is None


def test_surveys_flags_and_apply(db, tmp_path):
    from dosetrack import surveys as SV
    from dosetrack.models import Device, PhysicsSurvey

    c = _tech_setup(db, tmp_path)
    with db.session_scope() as s:
        dev = s.query(Device).filter(Device.category == "XA").first()
        did = dev.id
        assert any(u["due"] == "overdue" for u in SV.unit_status(s))
    _login(c, "phys", "physicist-pw-123")
    tok = _csrf(c, "/surveys")
    d1 = (date.today() - timedelta(days=380)).isoformat()
    c.post("/surveys/save", data={"csrf": tok, "device_id": did, "survey_date": d1, "q_0": "kar", "disp_0": "10",
                                  "meas_0": "9", "q_1": "kap", "disp_1": "5", "meas_1": "5.2", "apply": "1"})
    r = c.post("/surveys/save", data={"csrf": tok, "device_id": did, "survey_date": date.today().isoformat(),
                                      "q_0": "kar", "disp_0": "10", "meas_0": "6", "q_1": "kap", "disp_1": "5",
                                      "meas_1": "5.3"}, follow_redirects=False)
    assert "OUT+OF+TOLERANCE" in r.headers["location"]
    with db.session_scope() as s:
        last = s.query(PhysicsSurvey).order_by(PhysicsSurvey.survey_date.desc()).first()
        kinds = {f[0] for f in last.result["per_q"]["kar"]["flags"]}
        assert kinds == {"out_of_tolerance", "drift"}
        assert abs(s.get(Device, did).kar_correction - 0.9) < 1e-9  # first survey applied, second not
    page = c.get(f"/surveys?device={did}").text
    assert "Correction factor, measured ÷ displayed (ratio)" in page and "Survey date (date)" in page
    # it shows up in the review queue
    assert "Physics survey" in c.get("/review").text
    r = c.post("/surveys/save", data={"csrf": tok, "device_id": did, "survey_date": date.today().isoformat(),
                                      "q_0": "kar", "disp_0": "0", "meas_0": "1"}, follow_redirects=False)
    assert "msg=" in r.headers["location"]


def test_site_switcher_and_rollup(db, tmp_path):
    from dosetrack.models import Device, Study
    from dosetrack.summary import build_summary

    c = _tech_setup(db, tmp_path)
    _ct_population(db, n=20, days=20)
    with db.session_scope() as s:
        for d in s.query(Device):
            d.institution = "North Hospital" if d.category == "CT" else "South Hospital"
        n_ct = s.query(Study).filter(Study.modality == "CT").count()
    from dosetrack.web import app as appmod

    appmod._SITE_CACHE["t"] = 0
    _login(c, "phys", "physicist-pw-123")
    page = c.get("/studies").text
    assert "North Hospital" in page and "All sites" in page
    tok = _csrf(c, "/studies")
    c.post("/site", data={"csrf": tok, "site": "North Hospital", "next": "/studies"})
    page = c.get("/studies").text
    assert "Emb" not in page  # the fluoro exam is at the other site
    c.post("/site", data={"csrf": tok, "site": "", "next": "/studies"})
    # roll-up: import a de-identified monthly summary from "another site"
    with db.session_scope() as s:
        data, summ = build_summary(s, date.today().strftime("%Y-%m"))
    r = c.post("/sites/import", data={"csrf": tok, "site_label": "Hospital B"},
               files={"file": ("s.zip", data, "application/zip")}, follow_redirects=False)
    assert "Imported" in r.headers["location"].replace("+", " ")
    page = c.get("/sites").text
    assert "Hospital B" in page and "Alerts (per 100 exams)" in page and "Month (YYYY-MM)" in page
    # tampered file is refused
    zin = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for n in zin.namelist():
            b = zin.read(n)
            if n.endswith("summary.json"):
                j = json.loads(b)
                j["exams_by_scanner"] = []
                b = json.dumps(j).encode()
            z.writestr(n, b)
    r = c.post("/sites/import", data={"csrf": tok, "site_label": "Hospital C"},
               files={"file": ("s.zip", out.getvalue(), "application/zip")}, follow_redirects=False)
    assert "checksum" in r.headers["location"]
    assert n_ct > 0
