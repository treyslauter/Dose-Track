"""v0.13: alert hygiene (grouping, delivery tiers, expected-high protocols, outcomes and threshold suggestions,
fatigue dashboard, routing, snooze)."""

import re
from datetime import datetime, timedelta

from tests.test_v07 import _login, _tech_setup


def _csrf(c, path="/alerts"):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)




def test_routing_delivery_and_grouping(db, tmp_path):
    from dosetrack import hygiene
    from dosetrack.models import Alert, AlertRule

    c = _tech_setup(db, tmp_path)  # one fluoro study with Ka,r 6 Gy -> SRDL alerts
    with db.session_scope() as s:
        al = s.query(Alert).all()
        assert al
        for a in al:
            assert a.delivery in hygiene.DELIVERY and a.routed_to
            if a.rule and a.rule.metric in ("rp_dose_gy", "psd_gy"):
                assert a.routed_to == "physicist"
            if a.severity == "critical":
                assert a.delivery == "immediate"
        leaders = [a for a in al if a.group_id is None]
        assert len(leaders) == 1 and len(al) >= 2  # several rules on one exam -> one problem
        r = AlertRule(name="x", modality="CT", scope="event", metric="ctdivol_mgy", threshold=1, severity="warning")
        assert hygiene.route_for(r) == "technologist,physicist" and hygiene.delivery_for(r) == "digest"
        r.route_to, r.delivery = "physicist", "inapp"
        assert hygiene.route_for(r) == "physicist" and hygiene.delivery_for(r) == "inapp"
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/alerts")
    assert r.status_code == 200 and "related" in r.text


def test_closing_leader_closes_group_but_not_more_severe(db, tmp_path):
    from dosetrack import hygiene
    from dosetrack.models import Alert

    c = _tech_setup(db, tmp_path)
    with db.session_scope() as s:
        al = s.query(Alert).order_by(Alert.id).all()
        leader = [a for a in al if a.group_id is None][0]
        members = hygiene.group_members(s, leader)
        # make one member more severe than the leader, the rest milder
        leader.severity = "warning"
        members[0].severity = "critical"
        for m in members[1:]:
            m.severity = "notice"
        hygiene.close(s, leader, "acknowledged", "phys", "appropriate")
        assert leader.status == "acknowledged" and leader.outcome == "appropriate"
        assert members[0].status == "open" and members[0].group_id is None  # promoted, still open
        assert all(m.status == "acknowledged" for m in members[1:])


def test_outcome_required_and_snooze(db, tmp_path):
    from dosetrack.models import Alert, AlertSnooze

    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    with db.session_scope() as s:
        aid = s.query(Alert).filter(Alert.group_id.is_(None)).first().id
        warn = s.query(Alert).filter(Alert.severity != "critical").first()
        wid = warn.id if warn else None
    tok = _csrf(c, f"/alerts/{aid}")
    r = c.post(f"/alerts/{aid}", data={"csrf": tok, "action": "acknowledge"}, follow_redirects=False)
    assert "Choose+an+outcome" in r.headers["location"]
    r = c.post(f"/alerts/{aid}/snooze", data={"csrf": tok, "days": 7, "reason": "known protocol change", "scope": "alert"},
               follow_redirects=False)
    assert r.status_code == 303
    with db.session_scope() as s:
        a = s.get(Alert, aid)
        assert a.snoozed_until > datetime.now() + timedelta(days=6) and "protocol change" in a.snooze_reason
    assert f'href="/alerts/{aid}"' not in c.get("/alerts").text  # hidden by default
    assert f'href="/alerts/{aid}"' in c.get("/alerts?snoozed=only").text
    if wid:
        r = c.post(f"/alerts/{wid}/snooze", data={"csrf": tok, "days": 28, "reason": "review in 4 weeks", "scope": "rule_device"},
                   follow_redirects=False)
        with db.session_scope() as s:
            w = s.get(Alert, wid)
            if w.severity != "critical":
                sz = s.query(AlertSnooze).one()
                assert sz.rule_id == w.rule_id and sz.device_id == w.study.device_id
    r = c.post(f"/alerts/{aid}", data={"csrf": tok, "action": "acknowledge", "outcome": "action"}, follow_redirects=False)
    with db.session_scope() as s:
        assert s.get(Alert, aid).outcome == "action" and s.get(Alert, aid).status == "acknowledged"


def test_expected_high_protocol_relaxes_technique_not_safety():
    from types import SimpleNamespace

    from dosetrack import hygiene
    from dosetrack.models import AlertRule

    sp = SimpleNamespace(expected_high=True, expected_factor=2.0, drl_ctdivol_mgy=60.0, drl_dlp_mgycm=None,
                         drl_kap_gycm2=None, name="CT brain perfusion")
    st = SimpleNamespace(standard_protocol=sp)
    tech = AlertRule(name="t", modality="CT", scope="event", metric="ctdivol_mgy", threshold=80, severity="warning")
    thr, note = hygiene.expected_high_threshold(tech, st, 80)
    assert thr == 120 and "Expected-high" in note
    dlp = AlertRule(name="d", modality="CT", scope="study", metric="dlp_mgycm", threshold=2000, severity="warning")
    assert hygiene.expected_high_threshold(dlp, st, 2000)[0] == 4000  # no DRL: factor x generic limit
    safety = AlertRule(name="s", modality="CT", scope="study", metric="ctdivol_sum_mgy", threshold=1000, severity="critical")
    assert hygiene.expected_high_threshold(safety, st, 1000) == (1000, "")
    cum = AlertRule(name="c", modality="CT", scope="cumulative", metric="effective_dose_msv", threshold=100)
    assert hygiene.expected_high_threshold(cum, st, 100) == (100, "")
    sp.drl_ctdivol_mgy = 20.0  # never stricter than the generic limit
    assert hygiene.expected_high_threshold(tech, st, 80)[0] == 80


def test_threshold_suggestion():
    from types import SimpleNamespace

    from dosetrack import hygiene
    from dosetrack.models import AlertRule

    r = AlertRule(name="r", modality="CT", scope="event", metric="ctdivol_mgy", threshold=50, severity="warning")
    closed = [SimpleNamespace(outcome="appropriate", value=50 + i) for i in range(27)] + \
             [SimpleNamespace(outcome="action", value=90.0)]
    sg = hygiene.suggest_threshold(r, closed)
    assert sg and sg["value"] and 50 < sg["value"] <= 90 * 0.99 and "kept all 1" in sg["text"]
    assert hygiene.suggest_threshold(r, closed[:10]) is None  # too few
    r.severity = "critical"
    assert hygiene.suggest_threshold(r, closed) is None


def test_fatigue_page_digest_and_kpi(db, tmp_path, monkeypatch):
    from dosetrack import hygiene
    from dosetrack.models import Alert

    sent = []
    monkeypatch.setattr("dosetrack.notify.send_text_to", lambda role, subj, body: sent.append((role, subj, body)) or True)
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    r = c.get("/alerts/fatigue")
    assert r.status_code == 200 and "per 100 exams" in r.text and "By rule" in r.text
    assert "title: { display: true, text: 'Week starting (date)' }" in r.text
    with db.session_scope() as s:
        for a in s.query(Alert).all():
            a.delivery = "digest"
        res = hygiene.send_digest(s)
        assert res.get("physicist") and sent and "Daily digest" in sent[0][1] and "Tech^Test" not in sent[0][2]
        assert hygiene.send_digest(s) == {}  # not sent twice
    tok = _csrf(c, "/alerts/fatigue")
    r = c.post("/dashboards/new", data={"csrf": tok, "source": "preset:blank"}, follow_redirects=True)
    from dosetrack import dashboards as dash
    assert "alerts_per_100" in dash.KPI_METRICS


def test_immediate_notification_rules():
    from types import SimpleNamespace
    from dosetrack.notify import _should_notify

    base = dict(snoozed_until=None, group_id=None, severity="critical", delivery="immediate")
    assert _should_notify(SimpleNamespace(**base))
    assert not _should_notify(SimpleNamespace(**{**base, "delivery": "digest"}))
    assert not _should_notify(SimpleNamespace(**{**base, "snoozed_until": datetime.now() + timedelta(days=1)}))
    assert not _should_notify(SimpleNamespace(**{**base, "severity": "warning", "group_id": 5}))
    assert _should_notify(SimpleNamespace(**{**base, "group_id": 5}))  # a critical repeat still pages


def test_most_severe_alert_leads_the_group(db, tmp_path):
    from dosetrack.alerts import SEVERITIES
    from dosetrack.models import Alert

    _tech_setup(db, tmp_path)
    with db.session_scope() as s:
        al = s.query(Alert).all()
        leader = [a for a in al if a.group_id is None][0]
        assert SEVERITIES.index(leader.severity) == max(SEVERITIES.index(a.severity) for a in al)
