"""Edition branding: the product name shows in the header, page title and sign-in page."""
from fastapi.testclient import TestClient


def test_brand_on_login_page(db):
    from dosetrack import BRAND_NAME
    from dosetrack.web.app import create_app

    assert BRAND_NAME == "One Physics DoseTrack"
    c = TestClient(create_app())
    page = c.get("/login").text
    assert "One Physics DoseTrack" in page and "<title>" in page


def test_logo_and_typeface(db):
    from dosetrack.web.app import create_app

    c = TestClient(create_app())
    page = c.get("/login").text
    assert "/static/brand/onephysics-logo-color.png" in page and "/static/brand/onephysics-icon.png" in page
    for f in ("onephysics-logo-color.png", "onephysics-icon.png", "sora-latin.woff2", "sora-OFL.txt"):
        assert c.get(f"/static/brand/{f}").status_code == 200
    css = c.get("/static/style.css").text
    assert "--brand: #0085c5" in css and "http" not in css  # nothing is loaded from outside the hospital network


def test_renamed_product_drops_the_logo(db):
    from dosetrack.web.app import create_app, templates

    g = templates.env.globals
    before = g["brand"], g["brand_logo"]
    try:
        g.update(brand="Mercy Dose", brand_logo="")
        page = TestClient(create_app()).get("/login").text
    finally:
        g.update(brand=before[0], brand_logo=before[1])
    assert "Mercy Dose" in page and "onephysics-logo" not in page
