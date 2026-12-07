"""Phase 8 tests for the FoodoraX editorial landing page and navigation."""

from io import BytesIO
from unittest.mock import Mock


def test_landing_page_renders_identity_sections_and_real_metrics(client):
    res = client.get("/")
    assert res.status_code == 200
    html = res.data.decode("utf-8")

    assert "Speak. Connect. Share." in html
    assert "Good food deserves" in html
    assert "another destination." in html
    assert "The Coordination Gap" in html
    assert "How FoodoraX moves surplus from kitchen to community" in html
    assert "Rule-based NGO matching you can explain to anyone" in html
    assert "Real activity recorded in this FoodoraX instance" in html
    assert "hero-flowchart" in html
    assert "/static/images/hero-community-meals.svg" in html
    assert "/join-ngo" in html

    # Verify requested top navigation tabs and confirm Voice feature is completely removed
    for label in ("Home", "For Donors", "For NGOs", "Impact", "Map", "Donor Hub"):
        assert label in html
    assert 'href="/voice"' not in html
    assert "Multilingual Voice Intake" not in html
    assert 'id="for-donors"' in html
    assert 'id="for-ngos"' in html


def test_public_impact_page_renders(client):
    res = client.get("/impact")
    assert res.status_code == 200
    assert "Redistribution &amp; Social Impact" in res.data.decode("utf-8")


def test_register_page_preselects_ngo_role_from_query_param(client):
    res = client.get("/register?role=ngo")
    assert res.status_code == 200
    html = res.data.decode("utf-8")
    assert '<option value="ngo" selected>' in html


def test_ngo_web_registration_displays_manual_certificate_message_and_can_login(
    client, monkeypatch, tmp_path, app
):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(
        return_value=[{"lat": "12.9301", "lon": "77.5840", "display_name": "Jayanagar, Bengaluru"}]
    )
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: resp)

    reg = client.post(
        "/register",
        data={
            "role": "ngo",
            "full_name": "Meera Nair",
            "email": "meera@seva.org",
            "phone": "9876501234",
            "password": "NgoPassword123!",
            "preferred_language": "en",
            "organisation_name": "Seva Kitchen Trust",
            "ngo_type": "trust",
            "registration_number": "KA-BLR-9911",
            "description": "Distributing cooked meals across South Bengaluru.",
            "street_address": "18 4th Block",
            "area_locality": "Jayanagar",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560011",
            "max_capacity_portions": "150",
            "documents": (BytesIO(b"%PDF-1.4\n%cert\n"), "certificate.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert reg.status_code == 200
    reg_html = reg.data.decode("utf-8")
    assert "certificates will be verified manually" in reg_html
    assert "officially registered under FoodoraX after the verification is completed" in reg_html

    # NGO logs in via /login and sees manual verification status on NGO Hub
    login = client.post(
        "/login",
        data={"email": "meera@seva.org", "password": "NgoPassword123!"},
        follow_redirects=True,
    )
    assert login.status_code == 200
    dash_html = login.data.decode("utf-8")
    assert "PENDING_VERIFICATION" in dash_html
    assert "officially registered under FoodoraX after the verification is completed" in dash_html
