"""v0.15: new scanners without code updates: extras, report tree, aliases, re-read, coverage, plausibility."""
import datetime
import random
import re

import pytest
from fastapi.testclient import TestClient

from tests.test_v07 import _login


def _ct(seed=1, uid=None):
    from dosetrack.demo import DEVICES, make_ct_rdsr

    dev = [d for d in DEVICES if d["station"] == "CT-MAIN-2"][0]
    pat = dict(id=f"V{seed}", name="Test^Vendor", dob=datetime.date(1960, 1, 1), sex="F")
    ds = make_ct_rdsr(pat, datetime.datetime.now() - datetime.timedelta(days=1, hours=seed), dev, exam="abdpel",
                      rng=random.Random(seed))
    return ds


def _vendorize(ds, rename_ctdi=True, dlp_unit=None):
    """Make the report look like an unfamiliar scanner: CTDIvol under a vendor code, odd unit, private tags."""
    for item in ds.ContentSequence:
        if item.ConceptNameCodeSequence[0].CodeValue != "113819":
            continue
        for sub in item.ContentSequence:
            if sub.ConceptNameCodeSequence[0].CodeValue != "113829":
                continue
            for d in sub.ContentSequence:
                c = d.ConceptNameCodeSequence[0]
                if c.CodeValue == "113830" and rename_ctdi:
                    c.CodeValue, c.CodingSchemeDesignator, c.CodeMeaning = "CTDIV", "99VEND", "Vendor CTDIvol"
                if c.CodeValue == "113838" and dlp_unit:
                    d.MeasuredValueSequence[0].MeasurementUnitsCodeSequence[0].CodeValue = dlp_unit
    blk = ds.private_block(0x0019, "VENDOR DOSE 1", create=True)
    blk.add_new(0x23, "DS", "12.5")
    blk.add_new(0x24, "LO", "SmartmA ON")
    return ds


def test_parser_keeps_unknown_items_and_applies_aliases():
    from dosetrack.rdsr.parser import parse_dataset

    r = parse_dataset(_vendorize(_ct(), dlp_unit="weird"))
    real = [e for e in r.events if (e.ct_acquisition_type or "").lower() != "constant angle acquisition"]
    assert all(e.ctdivol_mgy is None for e in real)
    assert all("99VEND:CTDIV" in e.extras for e in r.events)
    assert r.extras["PRIV:0019:VENDOR DOSE 1:23"] == 12.5 and r.extras["PRIV:0019:VENDOR DOSE 1:24"] == "SmartmA ON"
    assert r.extra_meta["99VEND:CTDIV"]["meaning"] == "Vendor CTDIvol"
    assert any("Unknown DLP unit 'weird'" in w for w in r.unit_issues) and r.tree["ch"]
    r2 = parse_dataset(_vendorize(_ct()), {("99VEND", "CTDIV"): "113830"})
    assert all(e.ctdivol_mgy is not None for e in r2.events)
    assert all("99VEND:CTDIV" not in e.extras for e in r2.events) and r2.aliases_used == ["99VEND:CTDIV"]


def test_plausibility_flags_unit_slips_without_changing_values():
    from dosetrack import plausibility
    from dosetrack.rdsr.parser import ParsedEvent, ParsedReport

    rep = ParsedReport(sop_instance_uid="1", sop_class_uid="", kind="projection", modality="XA", patient_id="p",
                       issuer="", patient_name=None, birth_date=None, sex=None, age_years=50, weight_kg=80,
                       height_m=None, study_instance_uid="1.2", accession_number=None,
                       study_datetime=datetime.datetime.now(), study_description=None, procedure_name=None,
                       performing_physician=None, operator=None, referring_physician=None, device_key="k",
                       manufacturer=None, model=None, serial_number=None, station_name=None, institution=None,
                       department=None)
    rep.dap_total_gycm2 = 25e4  # Gy.cm2 value read as Gy.m2
    rep.events = [ParsedEvent(event_uid="e1", dap_gycm2=10.0, kvp=80), ParsedEvent(event_uid="e2", dap_gycm2=12.0, kvp=-1)]
    iss = plausibility.check_report(rep)
    msgs = " | ".join(i["msg"] for i in iss)
    assert "Total KAP" in msgs and "25 Gy·cm² would be plausible" in msgs
    assert "kVp is negative" in msgs and "sum of the irradiation events" in msgs
    assert rep.dap_total_gycm2 == 25e4  # never changed
    merged = plausibility.merge(None, iss + [dict(iss[0], event_uid="e9")])
    assert len(merged) == len(iss)


def test_mammography_is_ignored_even_with_projection_container():
    from dosetrack.rdsr.parser import NotADoseReport, parse_dataset

    ds = _ct()
    ds.Modality = "MG"
    with pytest.raises(NotADoseReport):
        parse_dataset(ds)


def _setup(db):
    from dosetrack.auth import create_user
    from dosetrack.web.app import create_app

    with db.session_scope() as s:
        create_user(s, "phys", "physicist-pw-123", "physicist")
        create_user(s, "tech", "technologist-pw-1", "technologist")
    return TestClient(create_app())


def test_new_scanner_flow_coverage_alias_reread(db, tmp_path):
    from dosetrack import codealias, coverage, reparse
    from dosetrack.health import check_scanner_data
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Device, ReportCode, ReportTree, Study

    for i in range(4):
        assert ingest_dataset(_vendorize(_ct(seed=i + 1)), "test").status == "stored"
    with db.session_scope() as s:
        dev = s.query(Device).one()
        r = coverage.device_report(s, dev)
        ctdi = next(f for f in r["fields"] if f["key"] == "ctdivol_mgy")
        assert ctdi["status"] == "missing" and r["status"] == "fail" and r["new"]
        assert any(x["key"] == "99VEND:CTDIV" and x["vendor"] for x in r["extras"])
        rc = s.query(ReportCode).filter_by(key="99VEND:CTDIV", level="event").one()
        assert rc.n_reports == 4 and dev.id in rc.device_ids
        assert s.query(ReportTree).count() == 4
        assert check_scanner_data(s)["status"] == "warn"
        st = s.query(Study).first()
        assert st.ctdivol_max_mgy is None and "PRIV:0019:VENDOR DOSE 1:23" in st.extras
        codealias.add(s, "99VEND:CTDIV", "113830", "Vendor CTDIvol", "seen on new CT", "phys")
    with db.session_scope() as s:
        res = reparse.run(s)
        assert res.changed_studies == 4 and res.values_filled > 0 and res.values_changed == 0, res.summary()
    with db.session_scope() as s:
        for st in s.query(Study):
            assert st.ctdivol_max_mgy and st.ctdivol_max_mgy > 1
            assert all("99VEND:CTDIV" not in (e.extras or {}) for e in st.events)
        dev = s.query(Device).one()
        assert coverage.device_report(s, dev)["status"] != "fail"
    # a new report from the same scanner uses the alias straight away
    assert ingest_dataset(_vendorize(_ct(seed=9)), "test").status == "stored"
    with db.session_scope() as s:
        assert s.query(Study).order_by(Study.id.desc()).first().ctdivol_max_mgy > 1


def test_reread_recovers_earlier_failures(db, monkeypatch):
    from dosetrack import ingest, reparse
    from dosetrack.models import ReceivedObject, Study
    from dosetrack.rdsr.parser import RDSRParseError

    real = ingest.parse_dataset

    def broken(ds, aliases=None):
        raise RDSRParseError("parser could not read this vendor's report")

    monkeypatch.setattr(ingest, "parse_dataset", broken)
    assert ingest.ingest_dataset(_ct(seed=3), "test").status == "error"
    monkeypatch.setattr(ingest, "parse_dataset", real)  # "the upgrade"
    with db.session_scope() as s:
        res = reparse.run(s)
        assert res.retried == 1 and res.recovered == 1
    with db.session_scope() as s:
        assert s.query(Study).count() == 1
        assert s.query(ReceivedObject).filter_by(status="retried").count() == 1
        ro = s.query(ReceivedObject).filter_by(source="reparse").one()
        assert ro.status == "stored" and ro.path


def test_pages_custom_chart_and_permissions(db, tmp_path):
    from dosetrack import chartbuilder
    from dosetrack.ingest import ingest_dataset
    from dosetrack.models import Device, Study

    for i in range(3):
        ingest_dataset(_vendorize(_ct(seed=i + 1)), "test")
    c = _setup(db)
    _login(c, "phys", "physicist-pw-123")
    with db.session_scope() as s:
        did = s.query(Device).one().id
        sid = s.query(Study).first().id
    p = c.get("/system/scanners").text
    assert "missing" in p and "CTDIvol" in p
    d = c.get(f"/system/scanners/{did}").text
    assert "99VEND:CTDIV" in d and "Map to" in d and "VENDOR DOSE 1" in d
    assert "99VEND:CTDIV" in c.get("/system/codes").text
    t = c.get(f"/studies/{sid}/report").text
    assert "Vendor CTDIvol" in t and "kept as extra" in t
    tok = re.search(r'name="csrf" value="([^"]+)"', d).group(1)
    r = c.post("/system/aliases", data={"csrf": tok, "key": "99VEND:CTDIV", "target": "113830",
                                        "back": f"/system/scanners/{did}"}, follow_redirects=False)
    assert r.status_code == 303 and "now+reads+as+CTDIvol" in r.headers["location"]
    assert "→ CTDIvol" in c.get("/system/codes").text
    # extra items are custom-chart fields
    chartbuilder.reset_extras()
    with db.session_scope() as s:
        opts = chartbuilder.field_options(s)
        keys = [f["key"] for f in opts["fields"]["Other report items"]]
        assert "x:event:99VEND:CTDIV" in keys and "x:study:PRIV:0019:VENDOR DOSE 1:23" in keys
        out = chartbuilder.compute(s, {"level": "event", "chart": "hist", "x": "x:event:99VEND:CTDIV"}, 30)
        assert out.get("n", 0) > 0 and "Vendor CTDIvol" in out["xTitle"]
    c2 = TestClient(c.app)
    _login(c2, "tech", "technologist-pw-1")
    assert c2.get("/system/scanners").status_code == 403
    assert c2.get(f"/studies/{sid}/report").status_code == 403


from tests.conftest import SAMPLES  # noqa: E402

vendor_files = sorted(SAMPLES.glob("*.dcm")) if SAMPLES.is_dir() else []


@pytest.mark.skipif(not vendor_files, reason="set DOSETRACK_SAMPLES to a folder of vendor dose reports")
def test_real_vendor_reports_parse_and_keep_everything():
    import pydicom

    from dosetrack.rdsr.parser import NotADoseReport, parse_dataset

    for f in vendor_files:
        ds = pydicom.dcmread(str(f), force=True)
        try:
            r = parse_dataset(ds)
        except NotADoseReport:
            assert f.name.startswith(("MG", "ESR_non")), f.name
            continue
        assert r.tree and r.events, f.name
        if r.kind == "ct":
            real = [e for e in r.events if (e.ct_acquisition_type or "").lower() != "constant angle acquisition"]
            assert all(e.ctdivol_mgy is not None for e in real), f.name
        else:
            assert r.dap_total_gycm2 is not None or "noDAP" in f.name, f.name
