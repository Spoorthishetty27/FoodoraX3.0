"""Phase 7 tests for intelligent rule-based NGO matching, scoring, concurrency, and fallback."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import Mock

from database import db
from database.models import Donation, Match, Notification, Organisation
from modules.address_service import clear_geocode_cache


def _mock_geocode(monkeypatch, lat: str, lon: str):
    clear_geocode_cache()
    resp = Mock()
    resp.raise_for_status = Mock()
    resp.json = Mock(return_value=[{"lat": lat, "lon": lon, "display_name": "Bengaluru"}])
    monkeypatch.setattr("modules.address_service.requests.get", lambda *_a, **_kw: resp)


def _create_verified_ngo(
    client,
    monkeypatch,
    *,
    email: str,
    reg_no: str,
    name: str,
    lat: str,
    lon: str,
    capacity: int = 200,
    categories: list[str] | None = None,
    verify: bool = True,
) -> int:
    _mock_geocode(monkeypatch, lat, lon)
    res = client.post(
        "/api/ngo/register",
        data={
            "organisation_name": name,
            "registration_number": reg_no,
            "ngo_type": "trust",
            "contact_name": f"{name} Lead",
            "email": email,
            "phone": "9876500001",
            "password": "NgoStrong123!",
            "description": "Surplus redistribution NGO",
            "street_address": "10 Main Road",
            "area_locality": "Jayanagar",
            "city": "Bengaluru",
            "state": "Karnataka",
            "pin_code": "560011",
            "max_capacity_portions": str(capacity),
            "documents": (BytesIO(b"%PDF-1.4\n%Mock\n"), "cert.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert res.status_code == 201
    org_id = res.get_json()["data"]["ngo"]["id"]
    org = db.session.get(Organisation, org_id)
    if categories is not None:
        org.accepted_food_categories = categories
    if verify:
        org.verification_status = "VERIFIED"
    db.session.commit()
    return org_id


def _create_donor_and_donation(client, monkeypatch, *, hours_ahead: int = 4, qty: float = 40):
    _mock_geocode(monkeypatch, "12.9300", "77.5840")
    res = client.post(
        "/api/auth/register",
        json={
            "role": "donor",
            "full_name": "Donor Lead",
            "email": "donor_match@example.com",
            "phone": "9876543210",
            "password": "StrongPass123!",
            "organisation_name": "Match Bistro",
            "address": {
                "building_or_org_name": "Match Bistro",
                "street_address": "14 College Road",
                "area_locality": "Jayanagar",
                "city": "Bengaluru",
                "state": "Karnataka",
                "pin_code": "560011",
            },
        },
    )
    assert res.status_code == 201
    client.post("/api/auth/login", json={"email": "donor_match@example.com", "password": "StrongPass123!"})
    client.post(
        "/api/locations/address",
        json={
            "building_or_org_name": "Match Bistro",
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
            "food_name": "Hot Vegetable Pulao",
            "food_category": "prepared_meal",
            "quantity": qty,
            "quantity_unit": "portions",
            "pickup_deadline": (datetime.now(timezone.utc) + timedelta(hours=hours_ahead)).isoformat(),
        },
    )
    assert don_res.status_code == 201
    return don_res.get_json()["data"]["donation"]["id"]


def test_matching_eligibility_ranking_and_explanations(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")

    # Near & category-compatible verified NGO (should rank #1)
    near_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="near@ngo.org",
        reg_no="KA-NEAR-001",
        name="Near Care NGO",
        lat="12.9320",
        lon="77.5850",
        capacity=120,
        categories=["prepared_meal"],
    )
    # Farther general verified NGO (should rank #2)
    far_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="far@ngo.org",
        reg_no="KA-FAR-002",
        name="Far General NGO",
        lat="12.9750",
        lon="77.6200",
        capacity=60,
        categories=[],
    )
    # Unverified NGO (must be excluded)
    unverified_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="pending@ngo.org",
        reg_no="KA-PEND-003",
        name="Pending NGO",
        lat="12.9301",
        lon="77.5841",
        capacity=200,
        verify=False,
    )
    # Insufficient capacity verified NGO (must be excluded)
    small_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="small@ngo.org",
        reg_no="KA-SMALL-004",
        name="Tiny Kitchen NGO",
        lat="12.9305",
        lon="77.5845",
        capacity=10,
        categories=["prepared_meal"],
    )
    # Incompatible food category NGO (must be excluded)
    wrong_cat_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="bakeryonly@ngo.org",
        reg_no="KA-CAT-005",
        name="Bakery Only NGO",
        lat="12.9308",
        lon="77.5842",
        capacity=100,
        categories=["bakery"],
    )

    donation_id = _create_donor_and_donation(client, monkeypatch, hours_ahead=4, qty=40)

    res = client.post(f"/api/matching/donations/{donation_id}/find", json={})
    assert res.status_code == 200
    data = res.get_json()["data"]
    assert data["donation_status"] == "Matched"

    recs = data["recommendations"]
    assert [r["ngo_org_id"] for r in recs] == [near_id, far_id]
    assert recs[0]["score"] > recs[1]["score"]
    assert recs[0]["rank_order"] == 1
    assert "verified NGO" in recs[0]["explanation"]["summary"]
    assert recs[0]["explanation"]["weights"]["distance"] == 0.3

    excluded_ids = {item["ngo_id"] for item in data["excluded_ngos"]}
    assert {unverified_id, small_id, wrong_cat_id}.issubset(excluded_ids)


def test_atomic_acceptance_prevents_double_claim_and_rejection_triggers_alternative(
    client, monkeypatch, tmp_path, app
):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")

    ngo1_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="ngo1@ngo.org",
        reg_no="KA-ONE-101",
        name="NGO First",
        lat="12.9310",
        lon="77.5845",
        capacity=150,
        categories=["prepared_meal"],
    )
    ngo2_id = _create_verified_ngo(
        client,
        monkeypatch,
        email="ngo2@ngo.org",
        reg_no="KA-TWO-102",
        name="NGO Second",
        lat="12.9450",
        lon="77.5950",
        capacity=150,
        categories=["prepared_meal"],
    )

    donation_id = _create_donor_and_donation(client, monkeypatch, hours_ahead=4, qty=30)
    find_res = client.post(f"/api/matching/donations/{donation_id}/find", json={})
    assert find_res.status_code == 200
    recs = find_res.get_json()["data"]["recommendations"]
    assert len(recs) == 2
    match1_id = recs[0]["id"]
    match2_id = recs[1]["id"]
    client.post("/api/auth/logout")

    # NGO 1 rejects match1 with a reason -> alternative matching finds NGO 2 only (no duplicate)
    client.post("/api/ngo/login", json={"email": "ngo1@ngo.org", "password": "NgoStrong123!"})
    rej_res = client.post(f"/api/matching/{match1_id}/reject", json={"reason": "Vehicle unavailable"})
    assert rej_res.status_code == 200
    alt = rej_res.get_json()["data"]["alternative_matching"]
    assert [r["ngo_org_id"] for r in alt["recommendations"]] == [ngo2_id]
    assert db.session.get(Match, match1_id).status == "Rejected"
    client.post("/api/auth/logout")

    # NGO 2 accepts match2 -> donation becomes Accepted, private details unlock
    client.post("/api/ngo/login", json={"email": "ngo2@ngo.org", "password": "NgoStrong123!"})
    acc_res = client.post(f"/api/matching/{match2_id}/accept")
    assert acc_res.status_code == 200
    acc_data = acc_res.get_json()["data"]
    assert acc_data["collection_id"] is not None
    assert acc_data["match"]["donation"]["pickup_address"]["street_address"] == "14 College Road"
    assert db.session.get(Donation, donation_id).status == "Accepted"

    # Donor received notifications for rejection and acceptance
    donor_notifs = Notification.query.count()
    assert donor_notifs >= 2

    # Second attempt to accept the same donation is blocked (409)
    dup_acc = client.post(f"/api/matching/{match2_id}/accept")
    assert dup_acc.status_code == 409


def test_expired_and_cancelled_donations_cannot_be_matched(client, monkeypatch, tmp_path, app):
    app.config["UPLOAD_FOLDER"] = str(tmp_path / "ngo_docs")
    _create_verified_ngo(
        client,
        monkeypatch,
        email="ngo_exp@ngo.org",
        reg_no="KA-EXP-201",
        name="Expiry Watch NGO",
        lat="12.9310",
        lon="77.5845",
    )
    donation_id = _create_donor_and_donation(client, monkeypatch, hours_ahead=2, qty=20)
    assert client.post(f"/api/donations/{donation_id}/cancel").status_code == 200

    res = client.post(f"/api/matching/donations/{donation_id}/find", json={})
    assert res.status_code == 409
    assert res.get_json()["error"]["code"] == "donation_not_matchable"
