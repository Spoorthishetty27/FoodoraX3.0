"""Phase 3 tests for authentication, registration, sessions, CSRF, and RBAC."""

from app import create_app
from database import db
from database.models import User
from modules.authentication import create_admin_user


def _donor_payload(email: str = "canteen@college.edu") -> dict:
    return {
        "role": "donor",
        "full_name": "Kavya Shetty",
        "email": email,
        "phone": "9876543210",
        "password": "DonorPass123!",
        "preferred_language": "en",
        "organisation_name": "Campus Central Canteen",
        "donor_category": "college_canteen",
        "address": {
            "building_or_org_name": "Central Block Canteen",
            "street_address": "14 College Road",
            "area_locality": "Jayanagar",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560011",
        },
    }


def _ngo_payload(email: str = "seva@ngo.org") -> dict:
    return {
        "role": "ngo",
        "full_name": "Arjun Nair",
        "email": email,
        "phone": "9845012345",
        "password": "NgoStrong123!",
        "preferred_language": "kn",
        "organisation_name": "Hope Meals Foundation",
        "registration_number": "NGO-KA-2024-881",
        "max_capacity_portions": 200,
        "accepted_food_categories": ["prepared_meal", "cooked_staples"],
    }


def test_successful_donor_and_ngo_registration(client, db_session):
    res_donor = client.post("/api/auth/register", json=_donor_payload())
    assert res_donor.status_code == 201
    donor_json = res_donor.get_json()["data"]["user"]
    assert donor_json["role"] == "donor"
    assert donor_json["organisation"]["name"] == "Campus Central Canteen"
    assert "password" not in donor_json
    assert "password_hash" not in donor_json

    db_user = db_session.query(User).filter_by(email="canteen@college.edu").first()
    assert db_user is not None
    assert db_user.password_hash != "DonorPass123!"
    assert db_user.check_password("DonorPass123!") is True

    res_ngo = client.post("/api/auth/register", json=_ngo_payload())
    assert res_ngo.status_code == 201
    ngo_json = res_ngo.get_json()["data"]["user"]
    assert ngo_json["role"] == "ngo"
    assert ngo_json["organisation"]["verification_status"] == "PENDING_VERIFICATION"
    assert ngo_json["organisation"]["is_eligible_for_matching"] is False


def test_admin_public_self_registration_is_blocked(client):
    payload = _donor_payload("hacker@example.com")
    payload["role"] = "admin"
    res = client.post("/api/auth/register", json=payload)
    assert res.status_code == 403
    assert res.get_json()["error"]["code"] == "admin_registration_forbidden"


def test_duplicate_email_registration_rejected(client):
    first = client.post("/api/auth/register", json=_donor_payload("dup@example.com"))
    assert first.status_code == 201

    second = client.post("/api/auth/register", json=_donor_payload("DUP@example.com"))
    assert second.status_code == 409
    assert second.get_json()["error"]["code"] == "email_exists"


def test_manual_lat_lon_rejected_during_registration(client):
    payload = _donor_payload("coords@example.com")
    payload["address"]["latitude"] = 12.9716
    res = client.post("/api/auth/register", json=payload)
    assert res.status_code == 400
    assert res.get_json()["error"]["code"] == "manual_coordinates_not_allowed"


def test_login_incorrect_password_me_and_logout(client):
    client.post("/api/auth/register", json=_donor_payload("login@example.com"))

    bad_login = client.post(
        "/api/auth/login",
        json={"email": "login@example.com", "password": "WrongPassword99"},
    )
    assert bad_login.status_code == 401
    assert bad_login.get_json()["error"]["code"] == "invalid_credentials"

    good_login = client.post(
        "/api/auth/login",
        json={"email": "login@example.com", "password": "DonorPass123!"},
    )
    assert good_login.status_code == 200
    assert good_login.get_json()["data"]["redirect_url"] == "/donor/dashboard"

    me_res = client.get("/api/auth/me")
    assert me_res.status_code == 200
    assert me_res.get_json()["data"]["user"]["email"] == "login@example.com"
    assert "password_hash" not in me_res.get_json()["data"]["user"]

    logout_res = client.post("/api/auth/logout")
    assert logout_res.status_code == 200

    me_after = client.get("/api/auth/me")
    assert me_after.status_code == 401


def test_unauthenticated_access_blocked(client):
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/auth/admin-overview").status_code == 401

    for dashboard in ("/donor/dashboard", "/ngo/dashboard", "/admin/dashboard"):
        res = client.get(dashboard, follow_redirects=False)
        assert res.status_code == 302
        assert "/login" in res.headers["Location"]


def test_role_based_access_control_and_admin_protection(client, app):
    client.post("/api/auth/register", json=_donor_payload("donor_rbac@example.com"))
    client.post("/api/auth/register", json=_ngo_payload("ngo_rbac@example.com"))
    with app.app_context():
        create_admin_user("Platform Admin", "admin@foodorax.org", "AdminPass123!")

    # Donor logged in -> allowed donor dashboard, blocked from NGO & Admin
    client.post(
        "/api/auth/login",
        json={"email": "donor_rbac@example.com", "password": "DonorPass123!"},
    )
    assert client.get("/donor/dashboard").status_code == 200
    assert client.get("/ngo/dashboard").status_code == 403
    assert client.get("/admin/dashboard").status_code == 403
    assert client.get("/api/auth/admin-overview").status_code == 403
    client.post("/api/auth/logout")

    # NGO logged in -> allowed NGO dashboard, blocked from Donor & Admin
    client.post(
        "/api/auth/login",
        json={"email": "ngo_rbac@example.com", "password": "NgoStrong123!"},
    )
    assert client.get("/ngo/dashboard").status_code == 200
    assert client.get("/donor/dashboard").status_code == 403
    assert client.get("/admin/dashboard").status_code == 403
    assert client.get("/api/auth/admin-overview").status_code == 403
    client.post("/api/auth/logout")

    # Admin logged in -> allowed Admin dashboard & Admin API, blocked from Donor/NGO dashboards
    client.post(
        "/api/auth/login",
        json={"email": "admin@foodorax.org", "password": "AdminPass123!"},
    )
    assert client.get("/admin/dashboard").status_code == 200
    overview = client.get("/api/auth/admin-overview")
    assert overview.status_code == 200
    assert overview.get_json()["data"]["total_users"] == 3
    assert client.get("/donor/dashboard").status_code == 403
    assert client.get("/ngo/dashboard").status_code == 403


def test_html_form_login_and_csrf_protection():
    csrf_app = create_app("testing")
    csrf_app.config["WTF_CSRF_ENABLED"] = True
    with csrf_app.app_context():
        db.create_all()
        try:
            csrf_client = csrf_app.test_client()
            # POST without CSRF token must be rejected with 400
            rejected = csrf_client.post(
                "/login",
                data={"email": "nobody@example.com", "password": "Password123!"},
            )
            assert rejected.status_code == 400
        finally:
            db.session.remove()
            db.drop_all()
