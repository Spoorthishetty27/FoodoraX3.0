"""Phase 11 & End-to-End tests for collection tracking, OTP security, notifications, and analytics."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import Mock

from database import db
from database.models import Collection, Donation, ImpactRecord, Notification, Organisation
from modules.address_service import clear_geocode_cache
from modules.authentication import create_admin_user


def _mock_geocode(monkeypatch, lat: str, lon: str):
    clear_geocode_cache()
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=[{"lat": lat, "lon": lon, "display_name": "Bengaluru"}])
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: resp)


def _setup_accepted_collection(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    with app.app_context():
        create_admin_user("Admin Lead", "admin_col@foodorax.org", "AdminPass123!")

    # Register & verify NGO
    _mock_geocode(monkeypatch, "12.9310", "77.5845")
    ngo_res = client.post(
        "/api/ngo/register",
        data={
            "organisation_name": "Seva Distribution NGO",
            "registration_number": "KA-COL-501",
            "ngo_type": "trust",
            "contact_name": "Ananya",
            "email": "ngo_col@example.org",
            "phone": "9876500111",
            "password": "NgoStrong123!",
            "description": "Community kitchen",
            "street_address": "5 Gandhi Bazaar",
            "area_locality": "Basavanagudi",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560004",
            "max_capacity_portions": "200",
            "documents": (BytesIO(b"%PDF-1.4\n%Mock\n"), "cert.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert ngo_res.status_code == 201
    ngo_id = ngo_res.get_json()["data"]["ngo"]["id"]

    # Admin verifies NGO
    client.post("/api/auth/login", json={"email": "admin_col@foodorax.org", "password": "AdminPass123!"})
    assert client.post(f"/api/admin/ngos/{ngo_id}/approve", json={"notes": "Verified"}).status_code == 200
    client.post("/api/auth/logout")

    # Donor registers, creates donation, finds match
    _mock_geocode(monkeypatch, "12.9300", "77.5840")
    assert (
        client.post(
            "/api/auth/register",
            json={
                "role": "donor",
                "full_name": "Donor Chef",
                "email": "donor_col@example.org",
                "phone": "9876500222",
                "password": "StrongPass123!",
                "organisation_name": "Spice Canteen",
            },
        ).status_code
        == 201
    )
    client.post("/api/auth/login", json={"email": "donor_col@example.org", "password": "StrongPass123!"})
    client.post(
        "/api/locations/address",
        json={
            "building_or_org_name": "Spice Canteen",
            "street_address": "14 College Road",
            "area_locality": "Jayanagar",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560011",
        },
    )

    don_res = client.post(
        "/api/donations",
        json={
            "food_name": "Sambar & Rice",
            "food_category": "prepared_meal",
            "quantity": 50,
            "quantity_unit": "portions",
            "pickup_deadline": (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat(),
        },
    )
    assert don_res.status_code == 201
    donation_id = don_res.get_json()["data"]["donation"]["id"]

    find_res = client.post(f"/api/matching/donations/{donation_id}/find", json={})
    assert find_res.status_code == 200
    match_id = find_res.get_json()["data"]["recommendations"][0]["id"]
    client.post("/api/auth/logout")

    # NGO accepts match -> Collection created
    assert client.post("/api/ngo/login", json={"email": "ngo_col@example.org", "password": "NgoStrong123!"}).status_code == 200
    acc_res = client.post(f"/api/matching/{match_id}/accept")
    assert acc_res.status_code == 200
    collection_id = acc_res.get_json()["data"]["collection_id"]
    return donation_id, collection_id


def test_end_to_end_pickup_otp_distribution_notifications_and_analytics(client, monkeypatch, tmp_path, app):
    donation_id, collection_id = _setup_accepted_collection(client, monkeypatch, tmp_path, app)

    # 1. NGO schedules pickup and generates hashed OTP
    sched_res = client.post(
        f"/api/collections/{collection_id}/schedule",
        json={
            "scheduled_pickup_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            "notes": "Arriving in insulated van",
        },
    )
    assert sched_res.status_code == 200
    otp = sched_res.get_json()["data"]["handover_otp_once"]
    assert len(otp) == 6
    assert db.session.get(Collection, collection_id).handover_otp_hash != otp

    # 2. Invalid OTP rejected
    bad_otp = client.post(f"/api/collections/{collection_id}/verify-otp", json={"otp": "000000"})
    assert bad_otp.status_code == 400
    assert bad_otp.get_json()["error"]["code"] == "invalid_otp"

    # 3. Expired OTP rejected
    col_obj = db.session.get(Collection, collection_id)
    col_obj.otp_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.session.commit()
    exp_otp = client.post(f"/api/collections/{collection_id}/verify-otp", json={"otp": otp})
    assert exp_otp.status_code == 410
    assert exp_otp.get_json()["error"]["code"] == "otp_expired"

    # Regenerate fresh OTP and verify handover -> status becomes Collected
    sched2 = client.post(f"/api/collections/{collection_id}/schedule", json={})
    fresh_otp = sched2.get_json()["data"]["handover_otp_once"]
    ok_otp = client.post(
        f"/api/collections/{collection_id}/verify-otp",
        json={"otp": fresh_otp, "collected_quantity": 50},
    )
    assert ok_otp.status_code == 200
    assert ok_otp.get_json()["data"]["collection"]["status"] == "Collected"
    assert db.session.get(Donation, donation_id).status == "Collected"

    # 4. Reused OTP must be rejected
    reuse = client.post(f"/api/collections/{collection_id}/verify-otp", json={"otp": fresh_otp})
    assert reuse.status_code == 409
    assert reuse.get_json()["error"]["code"] == "otp_already_used"

    # 5. Distributed quantity exceeding collected quantity is rejected
    over_dist = client.post(
        f"/api/collections/{collection_id}/distribute",
        json={"distributed_quantity": 75},
    )
    assert over_dist.status_code == 422
    assert over_dist.get_json()["error"]["code"] == "exceeds_collected_quantity"

    # 6. Valid distribution marks Completed & creates ImpactRecord
    dist_ok = client.post(
        f"/api/collections/{collection_id}/distribute",
        json={"distributed_quantity": 45, "notes": "Served at shelter"},
    )
    assert dist_ok.status_code == 200
    dist_data = dist_ok.get_json()["data"]
    assert dist_data["collection"]["status"] == "Completed"
    assert dist_data["collection"]["remaining_quantity"] == 5.0
    assert dist_data["impact_recorded"] is True
    assert dist_data["estimated_meals"] == 45
    assert db.session.get(Donation, donation_id).status == "Completed"

    # 7. NGO analytics & Notification scoping
    ngo_stats = client.get("/api/analytics/ngo").get_json()["data"]
    assert ngo_stats["completed_distributions"] == 1
    assert ngo_stats["food_collected_quantity"] == 50.0
    assert ngo_stats["food_distributed_quantity"] == 45.0

    ngo_notifs = client.get("/api/notifications").get_json()["data"]["notifications"]
    assert len(ngo_notifs) >= 1

    # Switch to Donor -> donor cannot read NGO's notification ID, and creates a cancelled donation excluded from impact
    client.post("/api/auth/logout")
    client.post("/api/auth/login", json={"email": "donor_col@example.org", "password": "StrongPass123!"})
    ngo_notif_id = ngo_notifs[0]["id"]
    assert client.post(f"/api/notifications/{ngo_notif_id}/read").status_code == 403

    cancel_don = client.post(
        "/api/donations",
        json={
            "food_name": "Cancelled Extra Bread",
            "food_category": "bakery",
            "quantity": 100,
            "quantity_unit": "portions",
            "pickup_deadline": (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat(),
        },
    )
    cancel_id = cancel_don.get_json()["data"]["donation"]["id"]
    assert client.post(f"/api/donations/{cancel_id}/cancel").status_code == 200

    donor_stats = client.get("/api/analytics/donor").get_json()["data"]
    assert donor_stats["total_donations"] == 2
    assert donor_stats["completed_donations"] == 1
    assert donor_stats["cancelled_donations"] == 1
    assert donor_stats["estimated_meals"] == 45

    client.post("/api/auth/logout")
    client.post("/api/auth/login", json={"email": "admin_col@foodorax.org", "password": "AdminPass123!"})
    admin_stats = client.get("/api/analytics/admin").get_json()["data"]
    assert admin_stats["completed_donations"] == 1
    assert admin_stats["cancelled_donations"] == 1
    assert admin_stats["estimated_meals_served"] == 45  # Cancelled donation excluded


def test_collection_failure_and_unauthorized_access(client, monkeypatch, tmp_path, app):
    donation_id, collection_id = _setup_accepted_collection(client, monkeypatch, tmp_path, app)

    # Require failure reason
    assert client.post(f"/api/collections/{collection_id}/fail", json={}).status_code == 422

    # Record valid failure
    fail_res = client.post(
        f"/api/collections/{collection_id}/fail",
        json={"reason": "Kitchen closed before scheduled pickup"},
    )
    assert fail_res.status_code == 200
    assert fail_res.get_json()["data"]["collection"]["status"] == "Failed"
    assert db.session.get(Donation, donation_id).status == "Collection Failed"
    client.post("/api/auth/logout")

    # Another unauthorized donor cannot inspect or modify this collection
    client.post(
        "/api/auth/register",
        json={
            "role": "donor",
            "full_name": "Intruder",
            "email": "intruder@example.org",
            "phone": "9876500999",
            "password": "StrongPass123!",
            "organisation_name": "Intruder Org",
        },
    )
    client.post("/api/auth/login", json={"email": "intruder@example.org", "password": "StrongPass123!"})
    assert client.get(f"/api/collections/{collection_id}").status_code == 403
    assert client.post(f"/api/collections/{collection_id}/distribute", json={"distributed_quantity": 10}).status_code == 403
