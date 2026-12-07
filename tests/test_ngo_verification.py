"""Task 3 tests for NGO registration, document security, login status gating, and admin verification."""

from io import BytesIO
from unittest.mock import Mock

from database import db
from database.models import NGOVerificationAuditLog, Organisation
from modules.authentication import create_admin_user


def _mock_geocode(monkeypatch):
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(
        return_value=[{"lat": "12.9301", "lon": "77.5840", "display_name": "Jayanagar, Bengaluru"}]
    )
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: resp)


def _register_ngo_multipart(
    client,
    *,
    email: str = "hope@ngo.org",
    reg_no: str = "KA-BLR-2026-001",
    filename: str = "reg_cert.pdf",
    content: bytes = b"%PDF-1.4\n%Mock certificate\n",
    extra: dict | None = None,
):
    data = {
        "organisation_name": "Hope Meals Trust",
        "registration_number": reg_no,
        "ngo_type": "trust",
        "contact_name": "Meera Nair",
        "email": email,
        "phone": "9876501234",
        "password": "NgoStrong123!",
        "description": "Community meal redistribution in South Bengaluru.",
        "website": "https://hopemeals.example.org",
        "street_address": "18 4th Block",
        "area_locality": "Jayanagar",
        "city": "Bengaluru",
        "state": "Karnataka",
        "pin_code": "560011",
        "max_capacity_portions": "200",
        "documents": (BytesIO(content), filename),
    }
    if extra:
        data.update(extra)
    return client.post("/api/ngo/register", data=data, content_type="multipart/form-data")


def test_ngo_registration_pending_status_and_document_security(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    _mock_geocode(monkeypatch)

    # 1. Self-assigning VERIFIED status must be rejected
    tampered = _register_ngo_multipart(
        client,
        email="tamper@ngo.org",
        reg_no="KA-9999",
        extra={"verification_status": "VERIFIED"},
    )
    assert tampered.status_code == 403

    # 2. Invalid file type (.exe) must be rejected
    bad_file = _register_ngo_multipart(
        client,
        email="badfile@ngo.org",
        reg_no="KA-8888",
        filename="malware.exe",
        content=b"MZ...",
    )
    assert bad_file.status_code == 422

    # 3. Valid NGO registration saves as PENDING_VERIFICATION
    res = _register_ngo_multipart(client)
    assert res.status_code == 201
    ngo_data = res.get_json()["data"]["ngo"]
    assert ngo_data["verification_status"] == "PENDING_VERIFICATION"
    assert ngo_data["is_eligible_for_matching"] is False
    assert len(ngo_data["documents"]) == 1

    # 4. Duplicate email or duplicate registration number rejected
    dup_email = _register_ngo_multipart(client, email="hope@ngo.org", reg_no="KA-OTHER-99")
    assert dup_email.status_code == 409
    dup_reg = _register_ngo_multipart(client, email="other@ngo.org", reg_no="ka-blr-2026-001")
    assert dup_reg.status_code == 409


def test_full_ngo_verification_lifecycle_and_access_control(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    _mock_geocode(monkeypatch)

    with app.app_context():
        create_admin_user("Admin Lead", "admin@foodorax.org", "AdminPass123!")

    reg_res = _register_ngo_multipart(client)
    assert reg_res.status_code == 201
    ngo_id = reg_res.get_json()["data"]["ngo"]["id"]
    doc_id = reg_res.get_json()["data"]["ngo"]["documents"][0]["id"]

    # NGO attempts login before approval -> receives exact pending verification message
    pending_login = client.post(
        "/api/ngo/login",
        json={"email": "hope@ngo.org", "password": "NgoStrong123!"},
    )
    assert pending_login.status_code == 403
    assert pending_login.get_json()["error"]["code"] == "ngo_pending_verification"
    assert "awaiting admin verification" in pending_login.get_json()["error"]["message"]

    # Unauthenticated / non-admin cannot access admin NGO verification routes
    assert client.get("/api/admin/ngos").status_code == 401
    assert client.post(f"/api/admin/ngos/{ngo_id}/approve").status_code == 401

    # Sign in via general login to verify NGO cannot access protected operational routes or self-verify
    client.post("/api/auth/login", json={"email": "hope@ngo.org", "password": "NgoStrong123!"})
    assert client.get("/api/ngo/profile").status_code == 403
    assert client.get("/api/donations").status_code == 403
    assert client.get("/api/admin/ngos").status_code == 403
    client.post("/api/auth/logout")

    # Admin logs in, inspects documents, marks UNDER_REVIEW, then approves (VERIFIED)
    admin_login = client.post(
        "/api/auth/login",
        json={"email": "admin@foodorax.org", "password": "AdminPass123!"},
    )
    assert admin_login.status_code == 200

    queue_res = client.get("/api/admin/ngos?status=PENDING_VERIFICATION")
    assert queue_res.status_code == 200
    assert queue_res.get_json()["data"]["count"] == 1

    doc_download = client.get(f"/api/admin/ngos/{ngo_id}/documents/{doc_id}")
    assert doc_download.status_code == 200
    assert doc_download.data.startswith(b"%PDF")

    review_res = client.post(
        f"/api/admin/ngos/{ngo_id}/under-review",
        json={"notes": "Checking trust deed"},
    )
    assert review_res.status_code == 200
    assert review_res.get_json()["data"]["ngo"]["verification_status"] == "UNDER_REVIEW"

    client.post("/api/auth/logout")
    under_review_login = client.post(
        "/api/ngo/login",
        json={"email": "hope@ngo.org", "password": "NgoStrong123!"},
    )
    assert under_review_login.status_code == 403
    assert "currently being reviewed" in under_review_login.get_json()["error"]["message"]

    # Admin approves NGO
    client.post("/api/auth/login", json={"email": "admin@foodorax.org", "password": "AdminPass123!"})
    approve_res = client.post(
        f"/api/admin/ngos/{ngo_id}/approve",
        json={"notes": "Verified trust registration certificate"},
    )
    assert approve_res.status_code == 200
    approved_ngo = approve_res.get_json()["data"]["ngo"]
    assert approved_ngo["verification_status"] == "VERIFIED"
    assert approved_ngo["verified_by_admin_id"] is not None
    assert approved_ngo["verified_at"] is not None
    client.post("/api/auth/logout")

    # Approved NGO logs in and accesses profile + donations feed, but cannot self-modify status
    ok_login = client.post(
        "/api/ngo/login",
        json={"email": "hope@ngo.org", "password": "NgoStrong123!"},
    )
    assert ok_login.status_code == 200
    assert client.get("/api/ngo/profile").status_code == 200
    assert client.get("/api/donations").status_code == 200
    self_tamper = client.put("/api/ngo/profile", json={"verification_status": "SUSPENDED"})
    assert self_tamper.status_code == 403
    client.post("/api/auth/logout")

    # Admin suspends NGO -> suspended NGO cannot access operational features or login
    client.post("/api/auth/login", json={"email": "admin@foodorax.org", "password": "AdminPass123!"})
    suspend_res = client.post(
        f"/api/admin/ngos/{ngo_id}/suspend",
        json={"reason": "Repeated missed pickups"},
    )
    assert suspend_res.status_code == 200
    assert suspend_res.get_json()["data"]["ngo"]["verification_status"] == "SUSPENDED"
    client.post("/api/auth/logout")

    suspended_login = client.post(
        "/api/ngo/login",
        json={"email": "hope@ngo.org", "password": "NgoStrong123!"},
    )
    assert suspended_login.status_code == 403
    assert suspended_login.get_json()["error"]["code"] == "ngo_suspended"


def test_admin_rejection_shows_reason_and_audit_history(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    _mock_geocode(monkeypatch)
    with app.app_context():
        create_admin_user("Admin Lead", "admin2@foodorax.org", "AdminPass123!")

    reg_res = _register_ngo_multipart(client, email="rej@ngo.org", reg_no="KA-REJ-101")
    ngo_id = reg_res.get_json()["data"]["ngo"]["id"]

    client.post("/api/auth/login", json={"email": "admin2@foodorax.org", "password": "AdminPass123!"})
    # Reject without reason must fail validation
    no_reason = client.post(f"/api/admin/ngos/{ngo_id}/reject", json={})
    assert no_reason.status_code == 422

    rej_res = client.post(
        f"/api/admin/ngos/{ngo_id}/reject",
        json={"reason": "Uploaded PDF is blurred and unreadable."},
    )
    assert rej_res.status_code == 200
    assert rej_res.get_json()["data"]["ngo"]["verification_status"] == "REJECTED"
    client.post("/api/auth/logout")

    # Rejected NGO sees exact rejection reason on login attempt
    rej_login = client.post(
        "/api/ngo/login",
        json={"email": "rej@ngo.org", "password": "NgoStrong123!"},
    )
    assert rej_login.status_code == 403
    assert "blurred and unreadable" in rej_login.get_json()["error"]["message"]

    with app.app_context():
        logs = NGOVerificationAuditLog.query.filter_by(organisation_id=ngo_id).all()
        assert len(logs) == 2
        assert db.session.get(Organisation, ngo_id).verification_status == "REJECTED"
