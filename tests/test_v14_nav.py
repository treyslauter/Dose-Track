"""v0.14.1: grouped header menus keep every old link reachable and fit on one row."""
import re

from fastapi.testclient import TestClient

from tests.test_v07 import _login, _tech_setup

OLD_PHYS = ["/", "/review", "/alerts", "/studies", "/patients", "/analytics", "/benchmarks", "/quality", "/fleet",
            "/utilization", "/documents", "/reports", "/protocols", "/rules", "/devices", "/system", "/help", "/logout"]


def _header(html):
    return html[html.index('<header class="nav">'):html.index("</header>")]


def test_grouped_nav_keeps_links_and_marks_active(db, tmp_path):
    c = _tech_setup(db, tmp_path)
    _login(c, "phys", "physicist-pw-123")
    h = _header(c.get("/alerts/fatigue").text)
    hrefs = set(re.findall(r'href="([^"]+)"', h))
    assert set(OLD_PHYS) <= hrefs
    assert {"/surveys", "/sites", "/protocol-changes", "/followups", "/library", "/simulator"} <= hrefs
    # top-level items: 7 instead of 16
    top = re.findall(r'class="tab[ "]', h.split('aria-label="Account"')[0])
    assert len(top) <= 8
    # most specific link wins: Alert load, not Alerts
    assert re.search(r'<a role="menuitem" href="/alerts/fatigue" class="active"', h)
    assert not re.search(r'<a role="menuitem" href="/alerts" class="active"', h)
    assert "· Alert load" in h
    for path in sorted(hrefs - {"/logout"}):
        assert c.get(path).status_code == 200, path

    c2 = TestClient(c.app)
    _login(c2, "tech", "technologist-pw-1")
    h = _header(c2.get("/tech/prior").text)
    assert 'href="/tech/prior" class="tab active"' in h
    assert 'href="/tech" class="tab "' in h
    assert "/review" not in h and "/system" not in h
