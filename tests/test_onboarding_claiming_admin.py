"""End-to-end verification tests for Voice removal, strict passwords, dual-OTP onboarding,
Express 2-hour NGO SLA, unified OTP login, 2-step Admin 2FA, partial meal claiming,
GPS/Map reverse+search APIs, and Prepared Time renaming.
"""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import re
from unittest.mock import Mock

from database import db
from database.models import Donation, MealClaim, NGOProfile, Organisation, User
from modules.authentication import create_admin_user


def _extract_last_otp(captured_text: str) -> str:
    matches = re.findall(r"\b(\d{6})\b", captured_text)
    assert matches, f"No 6-digit OTP found in output: {captured_text!r}"
    return matches[-1]


def test_voice_routes_removed_and_impact_canvas_theme_loaded(client):
    assert client.get("/voice").status_code == 404
    assert client.get("/api/voice/sessions").status_code == 404

    landing = client.get("/")
    assert landing.status_code == 200
    html = landing.data.decode("utf-8")
    assert "Syne" in html
    assert "JetBrains+Mono" in html
    assert "fx-amber-band" in html
    assert "FOODORAX" in html
    assert "Voice" not in html

    filtered = client.get("/?start_date=2026-01-01&end_date=2026-12-31")
    assert filtered.status_code == 200

    css_res = client.get("/static/css/style.css")
    assert css_res.status_code == 200
    css = css_res.data.decode("utf-8")
    assert "#0B0D11" in css
    assert "#11141B" in css
    assert "#F5B70B" in css


def test_strict_password_validation_frontend_and_backend(client):
    for weak in ("Abc1!", "alllowercase1!", "NoNumbersHere!", "NoSpecial123", "TooLongPassword123!"):
        res = client.post(
            "/api/auth/register",
            json={
                "full_name": "Weak Test",
                "email": f"weak{hash(weak) % 10000}@example.com",
                "phone": "9876543210",
                "password": weak,
                "role": "donor",
                "organisation_name": "Weak Cafe",
                "donor_category": "restaurant",
            },
        )
        assert res.status_code == 400
        assert (
            res.get_json()["error"]["message"]
            == "Password must be 8-15 characters long and contain at least one uppercase letter, one number, and one special character."
        )

    reg_page = client.get("/register")
    assert reg_page.status_code == 200
    reg_html = reg_page.data.decode("utf-8")
    assert "password_validation.js" in reg_html
    assert "pw-rule-len" in reg_html
    assert "pw-rule-special" in reg_html


def test_dual_otp_ngo_onboarding_express_sla_and_unified_otp_login(client, capsys, tmp_path, app):
    app.config["VERIFICATION_DOCS_FOLDER"] = str(tmp_path / "verif_docs")

    # 1. Verify email + phone OTPs
    capsys.readouterr()
    e_send = client.post("/api/auth/send-otp", json={"identifier": "hope@ngo.org", "type": "email"})
    assert e_send.status_code == 200
    email_otp = _extract_last_otp(capsys.readouterr().out)
    assert client.post(
        "/api/auth/verify-otp",
        json={"identifier": "hope@ngo.org", "type": "email", "otp": email_otp},
    ).status_code == 200

    p_send = client.post("/api/auth/send-otp", json={"identifier": "9876543210", "type": "phone"})
    assert p_send.status_code == 200
    phone_otp = _extract_last_otp(capsys.readouterr().out)
    assert client.post(
        "/api/auth/verify-otp",
        json={"identifier": "9876543210", "type": "phone", "otp": phone_otp},
    ).status_code == 200

    # 2. Submitting NGO application WITHOUT mandatory additional_doc must fail & redirect
    missing_addl = client.post(
        "/register/ngo",
        data={
            "org_name": "Hope Express Trust",
            "reg_number": "KA-TRUST-2026-01",
            "official_email": "hope@ngo.org",
            "contact_phone": "9876543210",
            "contact_name": "Rohan Rao",
            "additional_doc_type": "PAN",
            "password": "NgoStrong123!",
            "confirm_password": "NgoStrong123!",
            "certificate_doc": (BytesIO(b"%PDF-1.4\n%regcert\n"), "cert.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert missing_addl.status_code == 200
    assert b"Uploading a supporting document (PAN/Govt ID/Trust Deed) is required." in missing_addl.data

    # Submit NGO application with both required documents & doc type
    res = client.post(
        "/register/ngo",
        data={
            "org_name": "Hope Express Trust",
            "reg_number": "KA-TRUST-2026-01",
            "official_email": "hope@ngo.org",
            "contact_phone": "9876543210",
            "contact_name": "Rohan Rao",
            "additional_doc_type": "PAN",
            "password": "NgoStrong123!",
            "confirm_password": "NgoStrong123!",
            "certificate_doc": (BytesIO(b"%PDF-1.4\n%regcert\n"), "cert.pdf"),
            "additional_doc": (BytesIO(b"%PDF-1.4\n%pan\n"), "pan.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert res.status_code in (200, 201, 302)

    ngo_prof = NGOProfile.query.filter_by(official_email="hope@ngo.org").first()
    assert ngo_prof is not None
    assert ngo_prof.verification_status == "pending"
    assert ngo_prof.is_authorized is False
    assert ngo_prof.certificate_doc_path
    assert ngo_prof.additional_doc_type == "PAN"
    assert ngo_prof.additional_doc_path
    assert ngo_prof.submitted_at is not None
    assert ngo_prof.sla_deadline is not None

    # 3. Unified OTP Login for NGO via phone
    client.post("/api/auth/logout")
    capsys.readouterr()
    unknown_login = client.post(
        "/api/auth/login-otp/send",
        json={"role": "ngo", "channel": "email", "identifier": "missing@ngo.org"},
    )
    assert unknown_login.status_code == 404

    login_send = client.post(
        "/api/auth/login-otp/send",
        json={"role": "ngo", "channel": "phone", "identifier": "9876543210"},
    )
    assert login_send.status_code == 200
    login_otp = _extract_last_otp(capsys.readouterr().out)
    login_verify = client.post(
        "/api/auth/login-otp/verify",
        json={"role": "ngo", "channel": "phone", "identifier": "9876543210", "otp": login_otp},
    )
    assert login_verify.status_code == 200
    assert login_verify.get_json()["success"] is True

    # 4. Express 2-Hour SLA Status endpoint returns remaining_seconds and stage 2
    sla_res = client.post("/api/ngo/verify-status")
    assert sla_res.status_code == 200
    sla_data = sla_res.get_json()["data"]
    assert sla_data["status"] == "pending"
    assert sla_data["stage_number"] == 2
    assert sla_data["remaining_seconds"] > 0

    # Dashboard renders countdown timer
    dash = client.get("/ngo/dashboard")
    assert dash.status_code == 200
    assert b"sla-countdown" in dash.data


def test_donor_onboarding_gps_validation_and_geo_endpoints(client, capsys, tmp_path, app, monkeypatch):
    app.config["VERIFICATION_DOCS_FOLDER"] = str(tmp_path / "verif_docs")

    # Reject invalid/zero coordinates before creating donor
    capsys.readouterr()
    client.post("/api/auth/send-otp", json={"identifier": "kitchen@hotel.com", "type": "email"})
    e_otp = _extract_last_otp(capsys.readouterr().out)
    client.post("/api/auth/verify-otp", json={"identifier": "kitchen@hotel.com", "type": "email", "otp": e_otp})

    client.post("/api/auth/send-otp", json={"identifier": "9988776655", "type": "phone"})
    p_otp = _extract_last_otp(capsys.readouterr().out)
    client.post("/api/auth/verify-otp", json={"identifier": "9988776655", "type": "phone", "otp": p_otp})

    bad_coords = client.post(
        "/register/donor",
        data={
            "business_name": "Grand Spice Hotel",
            "address": "12 Residency Road",
            "pincode": "560025",
            "official_phone": "9988776655",
            "business_email": "kitchen@hotel.com",
            "latitude": "0",
            "longitude": "0",
            "password": "DonorPass123!",
            "confirm_password": "DonorPass123!",
            "business_proof_doc": (BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00"), "fssai.png"),
        },
        content_type="multipart/form-data",
    )
    assert bad_coords.status_code == 422

    # Valid GPS coordinates accepted
    good = client.post(
        "/register/donor",
        data={
            "business_name": "Grand Spice Hotel",
            "address": "12 Residency Road",
            "pincode": "560025",
            "official_phone": "9988776655",
            "business_email": "kitchen@hotel.com",
            "latitude": "12.9716",
            "longitude": "77.5946",
            "landmark_notes": "Service Gate 2",
            "password": "DonorPass123!",
            "confirm_password": "DonorPass123!",
            "business_proof_doc": (BytesIO(b"\x89PNG\r\n\x1a\n\x00\x00"), "fssai.png"),
        },
        content_type="multipart/form-data",
    )
    assert good.status_code in (200, 201, 302)

    # Test GET /api/geo/reverse and GET /api/geo/search with mocked Nominatim response
    rev_mock = Mock()
    rev_mock.raise_for_status = Mock()
    rev_mock.json = Mock(
        return_value={
            "display_name": "Residency Road, Bengaluru, 560025",
            "address": {"road": "Residency Road", "city": "Bengaluru", "postcode": "560025"},
        }
    )
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: rev_mock)
    rev_res = client.get("/api/geo/reverse?lat=12.9716&lon=77.5946")
    assert rev_res.status_code == 200
    assert rev_res.get_json()["data"]["pincode"] == "560025"

    search_mock = Mock()
    search_mock.raise_for_status = Mock()
    search_mock.json = Mock(
        return_value=[{"lat": "12.9716", "lon": "77.5946", "display_name": "Bengaluru, 560025", "address": {"postcode": "560025"}}]
    )
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: search_mock)
    search_res = client.get("/api/geo/search?q=560025")
    assert search_res.status_code == 200
    assert len(search_res.get_json()["data"]["results"]) == 1


def test_static_admin_auth_enlistment_and_partial_meal_claiming_lifecycle(client, capsys, tmp_path, app, monkeypatch):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "docs")
    app.config["VERIFICATION_DOCS_FOLDER"] = str(tmp_path / "verif_docs")
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=[{"lat": "12.9716", "lon": "77.5946", "display_name": "Bengaluru"}])
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: resp)

    # Unauthenticated visitor is redirected from /admin/verifications to /admin/login
    unauth = client.get("/admin/verifications", follow_redirects=False)
    assert unauth.status_code == 302
    assert "/admin/login" in unauth.location

    # Invalid static credentials rejected
    bad_admin = client.post(
        "/admin/login",
        data={"email": "admin@foodorax.org", "password": "WrongPassword123!"},
    )
    assert bad_admin.status_code == 401

    # Valid static admin login sets session['is_admin'] = True and redirects to /admin/verifications
    ok_admin = client.post(
        "/admin/login",
        data={"email": "admin@foodorax.org", "password": "AdminSecurePassword123!"},
        follow_redirects=False,
    )
    assert ok_admin.status_code == 302
    assert "/admin/verifications" in ok_admin.location
    with client.session_transaction() as sess:
        assert sess.get("is_admin") is True

    verif_page = client.get("/admin/verifications")
    assert verif_page.status_code == 200
    assert b"Genuineness Verification Checklist" in verif_page.data
    client.post("/logout")

    # Register Donor + 2 NGOs via standard API & verify NGOs by admin
    assert client.post(
        "/api/auth/register",
        json={
            "full_name": "Kitchen Lead",
            "email": "donor_partial@example.org",
            "phone": "9876543211",
            "password": "DonorPass123!",
            "role": "donor",
            "organisation_name": "Banyan Banquet",
            "donor_category": "banquet",
        },
    ).status_code == 201

    assert client.post(
        "/api/auth/register",
        json={
            "full_name": "NGO One",
            "email": "ngo1_partial@example.org",
            "phone": "9876543212",
            "password": "NgoStrong123!",
            "role": "ngo",
            "organisation_name": "Seva One",
            "ngo_type": "trust",
            "registration_number": "REG-001",
            "max_capacity_portions": 50,
        },
    ).status_code == 201
    assert client.post(
        "/api/auth/register",
        json={
            "full_name": "NGO Two",
            "email": "ngo2_partial@example.org",
            "phone": "9876543213",
            "password": "NgoStrong123!",
            "role": "ngo",
            "organisation_name": "Seva Two",
            "ngo_type": "trust",
            "registration_number": "REG-002",
            "max_capacity_portions": 50,
        },
    ).status_code == 201

    ngo1_org = Organisation.query.filter_by(contact_email="ngo1_partial@example.org").first()
    ngo2_org = Organisation.query.filter_by(contact_email="ngo2_partial@example.org").first()

    # Admin approves both NGOs via static admin session
    client.post("/admin/login", data={"email": "admin@foodorax.org", "password": "AdminSecurePassword123!"})
    assert client.post(f"/admin/approve-ngo/{ngo1_org.id}", follow_redirects=False).status_code == 302
    assert client.post(f"/admin/approve-ngo/{ngo2_org.id}", follow_redirects=False).status_code == 302
    client.post("/logout")

    # Donor creates a 20-meal batch WITHOUT prepared_time, allergen_info, or packaging_info
    client.post("/api/auth/login", json={"email": "donor_partial@example.org", "password": "DonorPass123!"})
    deadline = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    create_res = client.post(
        "/api/donations",
        json={
            "food_name": "Veg Pulao Batch",
            "food_category": "prepared_meal",
            "quantity": 20,
            "total_meals": 20,
            "quantity_unit": "portions",
            "pickup_deadline": deadline,
            "address": {
                "building_or_org_name": "Banyan Banquet",
                "street_address": "100 MG Road",
                "area_locality": "MG Road",
                "city": "Bengaluru",
                "state": "Karnataka",
                "pin_code": "560001",
                "country": "India",
            },
        },
    )
    assert create_res.status_code == 201
    don_data = create_res.get_json()["data"]["donation"]
    assert don_data["total_meals"] == 20
    assert don_data["remaining_meals"] == 20
    assert don_data["meal_claim_status"] == "available"
    assert "prepared_time" not in don_data
    assert "allergen_info" not in don_data
    assert "packaging_info" not in don_data
    don_id = don_data["id"]

    # Check create donation form no longer renders Prepared Time, Allergen Information, or Packaging Details
    form_html = client.get("/donations/new").data.decode("utf-8")
    assert "Prepared Time" not in form_html
    assert "Allergen Information" not in form_html
    assert "Packaging Details" not in form_html
    client.post("/api/auth/logout")

    # NGO 1 claims 10 meals
    client.post("/api/auth/login", json={"email": "ngo1_partial@example.org", "password": "NgoStrong123!"})
    c1 = client.post(f"/api/donations/{don_id}/claim", json={"meals_requested": 10})
    assert c1.status_code == 200
    c1_data = c1.get_json()["data"]
    assert c1_data["donation"]["remaining_meals"] == 10
    assert c1_data["donation"]["meal_claim_status"] == "partially_claimed"
    claim1_id = c1_data["claim"]["id"]
    client.post("/api/auth/logout")

    # NGO 2 claims 6 meals -> 4 remaining; over-claim 5 returns 409; cancel restores meals
    client.post("/api/auth/login", json={"email": "ngo2_partial@example.org", "password": "NgoStrong123!"})
    c2 = client.post(f"/api/donations/{don_id}/claim", json={"meals_requested": 6})
    assert c2.status_code == 200
    assert c2.get_json()["data"]["donation"]["remaining_meals"] == 4

    over = client.post(f"/api/donations/{don_id}/claim", json={"meals_requested": 5})
    assert over.status_code == 409

    # Finish claiming remaining 4 meals -> fully_claimed
    c3 = client.post(f"/api/donations/{don_id}/claim", json={"meals_requested": 4})
    assert c3.status_code == 200
    assert c3.get_json()["data"]["donation"]["remaining_meals"] == 0
    assert c3.get_json()["data"]["donation"]["meal_claim_status"] == "fully_claimed"
    client.post("/api/auth/logout")

    # NGO 1 cancels its 10-meal claim -> 10 meals return to pool -> partially_claimed
    client.post("/api/auth/login", json={"email": "ngo1_partial@example.org", "password": "NgoStrong123!"})
    cancel_res = client.post(f"/api/claims/{claim1_id}/cancel")
    assert cancel_res.status_code == 200
    refreshed = db.session.get(Donation, don_id)
    assert refreshed.remaining_meals == 10
    assert refreshed.meal_claim_status == "partially_claimed"
    assert db.session.get(MealClaim, claim1_id).claim_status == "cancelled"


def test_demo_otp_returned_and_csrf_protected_flows_work(tmp_path, monkeypatch):
    """Verify live CSRF-enabled browser flow works for OTP send/verify and static Admin login."""
    from config import DevelopmentConfig
    from app import create_app

    monkeypatch.setattr(DevelopmentConfig, "SQLALCHEMY_DATABASE_URI", f"sqlite:///{tmp_path / 'dev_csrf.db'}")
    dev_app = create_app("development")
    dev_app.config["VERIFICATION_DOCS_FOLDER"] = str(tmp_path / "verif_docs")
    with dev_app.app_context():
        db.create_all()

    dev_client = dev_app.test_client()

    # Extract CSRF token from NGO wizard page
    ngo_page = dev_client.get("/register/ngo")
    assert ngo_page.status_code == 200
    assert b"Supporting Document (Required) *" in ngo_page.data
    m = re.search(r'<meta name="csrf-token" content="([^"]+)"', ngo_page.data.decode("utf-8"))
    assert m
    csrf_tok = m.group(1)

    # Registration OTP endpoints return demo_otp when no SMS/Email gateway is configured
    e_res = dev_client.post(
        "/api/auth/send-otp",
        json={"identifier": "demo_ngo@example.org", "type": "email"},
        headers={"X-CSRFToken": csrf_tok},
    )
    assert e_res.status_code == 200
    e_json = e_res.get_json()
    assert e_json["delivery_mode"] == "demo"
    assert len(e_json["demo_otp"]) == 6

    p_res = dev_client.post(
        "/api/auth/send-otp",
        json={"identifier": "9876500002", "type": "phone"},
        headers={"X-CSRFToken": csrf_tok},
    )
    assert p_res.status_code == 200
    p_json = p_res.get_json()
    assert p_json["delivery_mode"] == "demo"
    assert len(p_json["demo_otp"]) == 6

    assert (
        dev_client.post(
            "/api/auth/verify-otp",
            json={"identifier": "demo_ngo@example.org", "type": "email", "otp": e_json["demo_otp"]},
            headers={"X-CSRFToken": csrf_tok},
        ).status_code
        == 200
    )
    assert (
        dev_client.post(
            "/api/auth/verify-otp",
            json={"identifier": "9876500002", "type": "phone", "otp": p_json["demo_otp"]},
            headers={"X-CSRFToken": csrf_tok},
        ).status_code
        == 200
    )

    # Register NGO with both mandatory documents under live CSRF, then authorize via static Admin login
    reg_res = dev_client.post(
        "/register/ngo",
        data={
            "csrf_token": csrf_tok,
            "org_name": "CSRF Seva Trust",
            "reg_number": "KA-2026-999",
            "contact_name": "Anita",
            "official_email": "demo_ngo@example.org",
            "contact_phone": "9876500002",
            "additional_doc_type": "Trust Deed",
            "password": "NgoStrong123!",
            "confirm_password": "NgoStrong123!",
            "certificate_doc": (BytesIO(b"%PDF-1.4\n%cert\n"), "cert.pdf"),
            "additional_doc": (BytesIO(b"%PDF-1.4\n%trust\n"), "deed.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert reg_res.status_code == 201

    adm_page = dev_client.get("/admin/login")
    assert adm_page.status_code == 200
    m2 = re.search(r'<meta name="csrf-token" content="([^"]+)"', adm_page.data.decode("utf-8"))
    adm_csrf = m2.group(1)

    adm_login = dev_client.post(
        "/admin/login",
        data={
            "csrf_token": adm_csrf,
            "email": "admin@foodorax.org",
            "password": "AdminSecurePassword123!",
        },
        follow_redirects=False,
    )
    assert adm_login.status_code == 302
    assert "/admin/verifications" in adm_login.location

    verif_html = dev_client.get("/admin/verifications").data.decode("utf-8")
    assert "CSRF Seva Trust" in verif_html
    assert "Trust Deed" in verif_html
    assert "Approve as Authorized NGO" in verif_html

    with dev_app.app_context():
        prof = NGOProfile.query.filter_by(official_email="demo_ngo@example.org").first()
        assert prof.is_authorized is False
        prof_id = prof.id

    approve_res = dev_client.post(
        f"/admin/approve/ngo/{prof_id}",
        data={"csrf_token": adm_csrf},
        follow_redirects=False,
    )
    assert approve_res.status_code == 302
    with dev_app.app_context():
        prof_after = db.session.get(NGOProfile, prof_id)
        assert prof_after.verification_status == "approved"
        assert prof_after.is_authorized is True

