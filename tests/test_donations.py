"""Phase 5 tests for food donation management, validation, lifecycle, safety, and NGO visibility."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from database import db
from database.models import Donation, Match, Organisation
from modules.address_service import clear_geocode_cache
from modules.authentication import create_admin_user
from modules.food_safety import SAFETY_DISCLAIMER


def _mock_http_json(payload):
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=payload)
    return resp


def _register_and_login(client, *, role: str, email: str, org_name: str) -> int:
    payload = {
        "role": role,
        "full_name": f"{org_name} Rep",
        "email": email,
        "phone": "9876543210",
        "password": "StrongPass123!",
        "organisation_name": org_name,
        "donor_category": "canteen" if role == "donor" else None,
        "max_capacity_portions": 200 if role == "ngo" else None,
    }
    res = client.post("/api/auth/register", json=payload)
    assert res.status_code == 201
    org_id = res.get_json()["data"]["user"]["organisation"]["id"]

    login_res = client.post(
        "/api/auth/login",
        json={"email": email, "password": "StrongPass123!"},
    )
    assert login_res.status_code == 200
    return org_id


def _save_address(client, monkeypatch, *, street: str, lat: str, lon: str) -> None:
    clear_geocode_cache()
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_args, **_kwargs: _mock_http_json(
            [{"lat": lat, "lon": lon, "display_name": f"{street}, Bengaluru, Karnataka"}]
        ),
    )
    res = client.post(
        "/api/locations/address",
        json={
            "building_or_org_name": "Test Hub",
            "street_address": street,
            "area_locality": "Jayanagar",
            "landmark": "Near Metro",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560011",
            "country": "India",
        },
    )
    assert res.status_code == 200


def _future_iso(hours: int = 4) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def _past_iso(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def test_valid_donation_creation_and_safety_warnings(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="donor1@example.com", org_name="Campus Kitchen"
    )
    _save_address(client, monkeypatch, street="14 College Road", lat="12.9298", lon="77.5838")

    # Complete donation with all safety metadata
    res = client.post(
        "/api/donations",
        json={
            "food_name": "Vegetable Pulao",
            "food_category": "prepared_meal",
            "description": "Freshly cooked lunch trays",
            "quantity": 60,
            "quantity_unit": "portions",
            "prepared_at": _past_iso(1),
            "storage_conditions": "hot_held",
            "allergen_info": "Contains cashews",
            "packaging_info": "Sealed stainless steel containers",
            "pickup_deadline": _future_iso(4),
            "additional_instructions": "Use Gate 2 loading bay",
        },
    )
    assert res.status_code == 201
    donation = res.get_json()["data"]["donation"]
    assert donation["status"] == "Available"
    assert donation["quantity"] == 60
    assert donation["safety_assessment"]["needs_human_review"] is False
    assert donation["safety_assessment"]["safety_disclaimer"] == SAFETY_DISCLAIMER
    assert donation["pickup_address"]["street_address"] == "14 College Road"

    # Missing storage_conditions triggers caution warning (never certifies safe)
    res_warn = client.post(
        "/api/donations",
        json={
            "food_name": "Plain Rice",
            "food_category": "cooked_staples",
            "quantity": 10,
            "quantity_unit": "kg",
            "pickup_deadline": _future_iso(3),
        },
    )
    assert res_warn.status_code == 201
    warn_data = res_warn.get_json()["data"]["donation"]["safety_assessment"]
    assert warn_data["needs_human_review"] is True
    assert len(warn_data["warnings"]) == 1


def test_invalid_quantity_missing_fields_and_invalid_dates(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="donor_val@example.com", org_name="Val Bakery"
    )
    _save_address(client, monkeypatch, street="8 Baker Street", lat="12.93", lon="77.58")

    # Missing required fields
    missing = client.post(
        "/api/donations",
        json={"food_name": "", "food_category": "bakery", "quantity": 5},
    )
    assert missing.status_code == 422

    # Quantity <= 0 rejected
    zero_qty = client.post(
        "/api/donations",
        json={
            "food_name": "Bread Loaves",
            "food_category": "bakery",
            "quantity": 0,
            "quantity_unit": "packets",
            "pickup_deadline": _future_iso(4),
        },
    )
    assert zero_qty.status_code == 422
    assert zero_qty.get_json()["error"]["code"] == "invalid_quantity"

    # Past pickup deadline rejected
    past_deadline = client.post(
        "/api/donations",
        json={
            "food_name": "Bread Loaves",
            "food_category": "bakery",
            "quantity": 10,
            "quantity_unit": "packets",
            "pickup_deadline": _past_iso(1),
        },
    )
    assert past_deadline.status_code == 422
    assert past_deadline.get_json()["error"]["code"] == "invalid_pickup_deadline"


def test_donor_ownership_permissions_and_cross_org_blocking(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="donor_a@example.com", org_name="Donor Alpha"
    )
    _save_address(client, monkeypatch, street="1 Alpha Road", lat="12.93", lon="77.58")

    res_create = client.post(
        "/api/donations",
        json={
            "food_name": "Sambar & Rice",
            "food_category": "prepared_meal",
            "quantity": 40,
            "quantity_unit": "portions",
            "pickup_deadline": _future_iso(5),
        },
    )
    assert res_create.status_code == 201
    donation_id = res_create.get_json()["data"]["donation"]["id"]

    # Register Donor Beta
    client.post("/api/auth/logout")
    beta_org_id = _register_and_login(
        client, role="donor", email="donor_b@example.com", org_name="Donor Beta"
    )
    _save_address(client, monkeypatch, street="2 Beta Road", lat="12.94", lon="77.59")

    # Cannot create donation for another organisation (Alpha org id != Beta org id)
    cross_create = client.post(
        "/api/donations",
        json={
            "donor_org_id": beta_org_id + 999,
            "food_name": "Cross Org Meal",
            "food_category": "prepared_meal",
            "quantity": 10,
            "quantity_unit": "portions",
            "pickup_deadline": _future_iso(5),
        },
    )
    assert cross_create.status_code == 403

    # Donor Beta cannot view, edit, or cancel Donor Alpha's donation
    assert client.get(f"/api/donations/{donation_id}").status_code == 403
    assert client.put(f"/api/donations/{donation_id}", json={"quantity": 25}).status_code == 403
    assert client.post(f"/api/donations/{donation_id}/cancel").status_code == 403


def test_editing_cancellation_and_status_transition_guards(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="donor_life@example.com", org_name="Lifecycle Hotel"
    )
    _save_address(client, monkeypatch, street="99 Residency Road", lat="12.97", lon="77.60")

    res = client.post(
        "/api/donations",
        json={
            "food_name": "Idli & Chutney",
            "food_category": "prepared_meal",
            "quantity": 50,
            "quantity_unit": "portions",
            "pickup_deadline": _future_iso(6),
        },
    )
    assert res.status_code == 201
    donation_id = res.get_json()["data"]["donation"]["id"]

    # Arbitrary status override via PUT is blocked
    bad_status = client.put(
        f"/api/donations/{donation_id}",
        json={"status": "Completed"},
    )
    assert bad_status.status_code == 400
    assert bad_status.get_json()["error"]["code"] == "status_override_forbidden"

    # Valid edit while Available succeeds
    edit_ok = client.put(
        f"/api/donations/{donation_id}",
        json={"quantity": 75, "allergen_info": "None known"},
    )
    assert edit_ok.status_code == 200
    assert edit_ok.get_json()["data"]["donation"]["quantity"] == 75

    # Valid workflow transitions on model, and invalid jumps rejected
    donation_obj = db.session.get(Donation, donation_id)
    with pytest.raises(ValueError):
        donation_obj.transition_to("Completed")  # Cannot skip Matched/Accepted/Collected/Distributed

    donation_obj.transition_to("Matched")
    donation_obj.transition_to("Accepted")
    db.session.commit()

    # Editing once Accepted is blocked (409 Conflict)
    edit_blocked = client.put(
        f"/api/donations/{donation_id}",
        json={"quantity": 20},
    )
    assert edit_blocked.status_code == 409
    assert edit_blocked.get_json()["error"]["code"] == "donation_not_editable"

    # Cancellation in Accepted state is allowed, then further cancellation is blocked
    cancel_ok = client.post(f"/api/donations/{donation_id}/cancel")
    assert cancel_ok.status_code == 200
    assert cancel_ok.get_json()["data"]["donation"]["status"] == "Cancelled"

    cancel_again = client.post(f"/api/donations/{donation_id}/cancel")
    assert cancel_again.status_code == 409


def test_expired_donations_and_ngo_visibility_privacy(client, monkeypatch):
    # 1. Donor creates one active donation and one that expires
    _register_and_login(
        client, role="donor", email="donor_vis@example.com", org_name="Visibility Bistro"
    )
    _save_address(client, monkeypatch, street="22 MG Road", lat="12.9750", lon="77.6050")

    active_res = client.post(
        "/api/donations",
        json={
            "food_name": "Fresh Fruit Boxes",
            "food_category": "fresh_produce",
            "quantity": 30,
            "quantity_unit": "boxes",
            "pickup_deadline": _future_iso(5),
        },
    )
    assert active_res.status_code == 201
    active_id = active_res.get_json()["data"]["donation"]["id"]

    expiring_res = client.post(
        "/api/donations",
        json={
            "food_name": "Morning Croissants",
            "food_category": "bakery",
            "quantity": 20,
            "quantity_unit": "trays",
            "pickup_deadline": _future_iso(2),
        },
    )
    assert expiring_res.status_code == 201
    expiring_id = expiring_res.get_json()["data"]["donation"]["id"]

    # Force expiring donation's deadline into the past in DB
    exp_obj = db.session.get(Donation, expiring_id)
    exp_obj.pickup_deadline = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.session.commit()

    # Check donor dashboard summary reflects real DB counts & auto-expires stale row
    summary_res = client.get("/api/donations/summary")
    assert summary_res.status_code == 200
    summary = summary_res.get_json()["data"]
    assert summary["total_donations"] == 2
    assert summary["available_donations"] == 1
    assert db.session.get(Donation, expiring_id).status == "Expired"

    # 2. Unverified NGO cannot see donations
    client.post("/api/auth/logout")
    ngo_org_id = _register_and_login(
        client, role="ngo", email="ngo_vis@example.com", org_name="Care Foundation"
    )
    _save_address(client, monkeypatch, street="50 Indiranagar", lat="12.9784", lon="77.6408")

    unverified_feed = client.get("/api/donations")
    assert unverified_feed.status_code == 403
    assert unverified_feed.get_json()["error"]["code"] == "ngo_not_verified"

    # 3. Verify NGO and verify feed hides Expired & masks donor private fields until Match Accepted
    ngo_org = db.session.get(Organisation, ngo_org_id)
    ngo_org.verification_status = "approved"
    ngo_org.is_active = True
    db.session.commit()

    verified_feed = client.get("/api/donations")
    assert verified_feed.status_code == 200
    items = verified_feed.get_json()["data"]["donations"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == active_id
    assert item["approximate_distance_km"] is not None
    # Private donor details must NOT be exposed before match acceptance
    assert item["donor_organisation"]["name"] == "Verified Food Donor"
    assert item["contact_phone"] is None
    assert "street_address" not in item["pickup_address"]

    # Once NGO has an Accepted match on the donation, private pickup details unlock
    match = Match(
        donation_id=active_id,
        ngo_org_id=ngo_org_id,
        score=92.0,
        distance_km=item["approximate_distance_km"],
        status="Accepted",
    )
    db.session.add(match)
    db.session.commit()

    detail_after_accept = client.get(f"/api/donations/{active_id}")
    assert detail_after_accept.status_code == 200
    accepted_data = detail_after_accept.get_json()["data"]["donation"]
    assert accepted_data["donor_organisation"]["name"] == "Visibility Bistro"
    assert accepted_data["contact_phone"] == "9876543210"
    assert accepted_data["pickup_address"]["street_address"] == "22 MG Road"


def test_html_donation_creation_and_dashboard_render(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="donor_html@example.com", org_name="HTML Canteen"
    )
    _save_address(client, monkeypatch, street="11 Church Street", lat="12.975", lon="77.604")

    res = client.post(
        "/donations/new",
        data={
            "food_name": "Dal Tadka & Roti",
            "food_category": "prepared_meal",
            "description": "Hot packed trays",
            "quantity": "35",
            "quantity_unit": "portions",
            "prepared_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "prepared_time": "00:01",
            "storage_conditions": "hot_held",
            "allergen_info": "Contains wheat",
            "packaging_info": "Foil containers",
            "pickup_deadline": (datetime.now(timezone.utc) + timedelta(hours=5)).strftime(
                "%Y-%m-%dT%H:%M"
            ),
            "additional_instructions": "Call on arrival",
            "contact_name": "Chef Rao",
            "contact_phone": "9876543210",
            "address_mode": "saved",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    assert b"Dal Tadka &amp; Roti" in res.data
    assert SAFETY_DISCLAIMER.encode("utf-8") in res.data

    dash = client.get("/donor/dashboard")
    assert dash.status_code == 200
    assert b"Dal Tadka &amp; Roti" in dash.data
