"""Edition branding: the product name shows in the header, page title and sign-in page."""
from fastapi.testclient import TestClient


def test_brand_on_login_page(db):
    from dosetrack import BRAND_NAME
    from dosetrack.web.app import create_app

    assert BRAND_NAME == "One Physics DoseTrack"
    c = TestClient(create_app())
    page = c.get("/login").text
    assert "One Physics DoseTrack" in page and "<title>" in page
