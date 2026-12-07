"""Phase 4 tests for address validation, internal geocoding, distance, nearby NGOs, and privacy."""

from unittest.mock import Mock
import pytest
import requests

from database.models import Address, Organisation
from modules.address_service import (
    clear_geocode_cache,
    haversine_distance_km,
)
from modules.authentication import create_admin_user


def _register_and_login(client, *, role: str, email: str, org_name: str) -> int:
    payload = {
        "role": role,
        "full_name": f"{org_name} Rep",
        "email": email,
        "phone": "9876543210",
        "password": "StrongPass123!",
        "organisation_name": org_name,
        "max_capacity_portions": 150 if role == "ngo" else None,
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


def _sample_address(street: str = "14 College Road") -> dict:
    return {
        "building_or_org_name": "Campus Canteen",
        "street_address": street,
        "area_locality": "Jayanagar",
        "landmark": "Near South End Circle",
        "city": "Bengaluru",
        "state": "Karnataka",
        "pin_code": "560011",
        "country": "India",
    }


def _mock_http_json(payload):
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=payload)
    return resp


def test_valid_address_geocoding_and_manual_coords_rejected(client, monkeypatch):
    clear_geocode_cache()
    _register_and_login(
        client, role="donor", email="donor_geo@example.com", org_name="Green Canteen"
    )

    # Users must never manually submit latitude/longitude
    manual = _sample_address()
    manual["latitude"] = 12.93
    manual["longitude"] = 77.58
    rejected = client.post("/api/locations/address", json=manual)
    assert rejected.status_code == 400
    assert rejected.get_json()["error"]["code"] == "manual_coordinates_not_allowed"

    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_args, **_kwargs: _mock_http_json(
            [
                {
                    "lat": "12.9298",
                    "lon": "77.5838",
                    "display_name": "Jayanagar, Bengaluru, Karnataka 560011, India",
                }
            ]
        ),
    )

    saved = client.post("/api/locations/address", json=_sample_address())
    assert saved.status_code == 200
    data = saved.get_json()["data"]
    assert data["geocoding"]["status"] == "resolved"
    assert data["address"]["latitude"] == pytest.approx(12.9298)
    assert data["address"]["longitude"] == pytest.approx(77.5838)
    assert data["address"]["geocoded_at"] is not None


def test_invalid_address_and_service_unavailable_do_not_invent_coords(client, monkeypatch):
    clear_geocode_cache()
    _register_and_login(
        client, role="donor", email="invalid_geo@example.com", org_name="Test Bakery"
    )

    # Case 1: Empty result from geocoding provider (invalid address)
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_args, **_kwargs: _mock_http_json([]),
    )
    res_empty = client.post(
        "/api/locations/address",
        json=_sample_address(street="999 Nonexistent Phantom Lane"),
    )
    assert res_empty.status_code == 200
    body_empty = res_empty.get_json()["data"]
    assert body_empty["geocoding"]["status"] == "failed"
    assert body_empty["address"]["latitude"] is None
    assert body_empty["address"]["longitude"] is None

    # Case 2: Geocoding provider timeout / network outage
    def _raise_timeout(*_args, **_kwargs):
        raise requests.Timeout("Connection timed out")

    monkeypatch.setattr("modules.address_service.requests.get", _raise_timeout)
    res_timeout = client.post(
        "/api/locations/address",
        json=_sample_address(street="22 Residency Road"),
    )
    assert res_timeout.status_code == 200
    body_timeout = res_timeout.get_json()["data"]
    assert body_timeout["geocoding"]["status"] == "failed"
    assert body_timeout["address"]["latitude"] is None
    assert body_timeout["address"]["longitude"] is None


def test_address_update_reuses_record_and_skips_repeat_geocode(client, db_session, monkeypatch):
    clear_geocode_cache()
    org_id = _register_and_login(
        client, role="donor", email="update_geo@example.com", org_name="City Kitchen"
    )

    calls = {"count": 0}

    def _fake_get(*_args, **_kwargs):
        calls["count"] += 1
        return _mock_http_json(
            [{"lat": "12.9716", "lon": "77.5946", "display_name": "Bengaluru, India"}]
        )

    monkeypatch.setattr("modules.address_service.requests.get", _fake_get)

    # First save calls geocoder once
    client.post("/api/locations/address", json=_sample_address())
    assert calls["count"] == 1

    # Submitting identical unchanged address skips redundant geocoder request
    res_same = client.post("/api/locations/address", json=_sample_address())
    assert res_same.status_code == 200
    assert calls["count"] == 1

    # Updating street address updates existing row without creating duplicate Address rows
    client.post("/api/locations/address", json=_sample_address(street="88 Brigade Road"))
    assert calls["count"] == 2
    assert db_session.query(Address).filter_by(organisation_id=org_id).count() == 1


def test_haversine_distance_calculation_and_missing_coords():
    # Bengaluru (~12.9716, 77.5946) to Jayanagar (~12.9298, 77.5838) ~ 4.8 km
    dist = haversine_distance_km(12.9716, 77.5946, 12.9298, 77.5838)
    assert dist is not None
    assert 4.0 <= dist <= 5.5

    assert haversine_distance_km(None, 77.5946, 12.9298, 77.5838) is None
    assert haversine_distance_km(12.9716, 77.5946, 12.9298, None) is None


def test_nearby_verified_ngos_and_exclusion_of_unverified(client, db_session, monkeypatch):
    clear_geocode_cache()

    # 1. Verified nearby NGO (~2.3 km from donor)
    ngo1_id = _register_and_login(
        client, role="ngo", email="ngo_near@example.org", org_name="Seva Near Trust"
    )
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            [{"lat": "12.9500", "lon": "77.5900", "display_name": "Lalbagh, Bengaluru"}]
        ),
    )
    client.post("/api/locations/address", json=_sample_address("Lalbagh Road"))
    client.post("/api/auth/logout")

    # 2. Unverified (pending) very close NGO -> MUST be excluded
    ngo2_id = _register_and_login(
        client, role="ngo", email="ngo_unverified@example.org", org_name="Unverified NGO"
    )
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            [{"lat": "12.9710", "lon": "77.5940", "display_name": "MG Road, Bengaluru"}]
        ),
    )
    client.post("/api/locations/address", json=_sample_address("MG Road"))
    client.post("/api/auth/logout")

    # 3. Verified far NGO (~30 km away) -> excluded by 10 km radius
    ngo3_id = _register_and_login(
        client, role="ngo", email="ngo_far@example.org", org_name="Far Out NGO"
    )
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            [{"lat": "13.2000", "lon": "77.7000", "display_name": "Devanahalli, Bengaluru"}]
        ),
    )
    client.post("/api/locations/address", json=_sample_address("Airport Road"))
    client.post("/api/auth/logout")

    # Approve ngo1 and ngo3 in DB; leave ngo2 pending
    db_session.get(Organisation, ngo1_id).verification_status = "approved"
    db_session.get(Organisation, ngo3_id).verification_status = "approved"
    assert db_session.get(Organisation, ngo2_id).verification_status == "PENDING_VERIFICATION"
    db_session.commit()

    # Donor saves location in central Bengaluru and searches within 10 km
    _register_and_login(
        client, role="donor", email="donor_search@example.com", org_name="Central Hotel"
    )
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            [{"lat": "12.9716", "lon": "77.5946", "display_name": "Central Bengaluru"}]
        ),
    )
    client.post("/api/locations/address", json=_sample_address("Residency Road"))

    res = client.get("/api/locations/nearby-ngos?radius_km=10")
    assert res.status_code == 200
    nearby = res.get_json()["data"]["nearby_ngos"]
    names = [item["name"] for item in nearby]
    assert names == ["Seva Near Trust"]
    assert "straight-line" in nearby[0]["distance_note"].lower()


def test_address_privacy_and_permissions(client, app, db_session, monkeypatch):
    clear_geocode_cache()

    # Donor A saves private address
    donor_a_id = _register_and_login(
        client, role="donor", email="donora@example.com", org_name="Donor A Kitchen"
    )
    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            [{"lat": "12.9716", "lon": "77.5946", "display_name": "Donor A Private"}]
        ),
    )
    res_a = client.post("/api/locations/address", json=_sample_address("Secret Lane 1"))
    donor_a_addr_id = res_a.get_json()["data"]["address"]["id"]
    assert donor_a_id > 0
    client.post("/api/auth/logout")

    # Unauthenticated access blocked
    assert client.get("/api/locations/map-data").status_code == 401
    assert client.get("/api/locations/nearby-ngos").status_code == 401
    assert client.get("/map", follow_redirects=False).status_code == 302

    # Donor B cannot query Donor A's private address_id or see Donor A on map-data
    _register_and_login(
        client, role="donor", email="donorb@example.com", org_name="Donor B Kitchen"
    )
    forbidden = client.get(f"/api/locations/nearby-ngos?address_id={donor_a_addr_id}")
    assert forbidden.status_code == 403

    map_b = client.get("/api/locations/map-data").get_json()["data"]
    assert "admin_donor_locations" not in map_b
    assert map_b["own_address"] is None
    client.post("/api/auth/logout")

    # Admin can view authorised oversight map data
    with app.app_context():
        create_admin_user("Admin User", "mapadmin@foodorax.org", "AdminPass123!")
    client.post(
        "/api/auth/login",
        json={"email": "mapadmin@foodorax.org", "password": "AdminPass123!"},
    )
    map_admin = client.get("/api/locations/map-data").get_json()["data"]
    assert len(map_admin["admin_donor_locations"]) == 1
    assert map_admin["admin_donor_locations"][0]["name"] == "Donor A Kitchen"


def test_reverse_geocode_server_validation(client, monkeypatch):
    _register_and_login(
        client, role="donor", email="pin@example.com", org_name="Pin Test Cafe"
    )

    # Reject out-of-range browser coordinates
    bad_pin = client.post(
        "/api/locations/reverse-geocode",
        json={"latitude": 999.0, "longitude": 77.5},
    )
    assert bad_pin.status_code == 400

    monkeypatch.setattr(
        "modules.address_service.requests.get",
        lambda *_a, **_k: _mock_http_json(
            {
                "name": "Vidhana Soudha",
                "display_name": "Vidhana Soudha, Bengaluru, Karnataka, 560001, India",
                "address": {
                    "road": "Dr Ambedkar Veedhi",
                    "suburb": "Sampangi Rama Nagar",
                    "city": "Bengaluru",
                    "state": "Karnataka",
                    "postcode": "560001",
                    "country": "India",
                },
            }
        ),
    )

    good_pin = client.post(
        "/api/locations/reverse-geocode",
        json={"latitude": 12.9797, "longitude": 77.5907},
    )
    assert good_pin.status_code == 200
    postal = good_pin.get_json()["data"]["postal_address"]
    assert postal["city"] == "Bengaluru"
    assert postal["pin_code"] == "560001"
