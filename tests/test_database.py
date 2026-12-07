"""Phase 2 tests for FoodoraX database schema, constraints, hashing, and relationships."""

from datetime import datetime, timedelta, timezone
import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError

from database.database import db
from database.models import (
    Address,
    Collection,
    DONATION_STATUSES,
    Donation,
    ImpactRecord,
    Match,
    NGOVerificationDocument,
    Notification,
    Organisation,
    User,
    VoiceSession,
)


def _create_user_and_org(
    session,
    *,
    email: str,
    role: str,
    org_name: str,
    verification_status: str = "pending",
    is_available: bool = True,
    max_capacity: int | None = 100,
) -> tuple[User, Organisation]:
    user = User(
        full_name=f"{org_name} Lead",
        email=email,
        phone="9876543210",
        role=role,
        preferred_language="en",
    )
    user.set_password("StrongPass123!")
    session.add(user)
    session.flush()

    org = Organisation(
        user_id=user.id,
        org_type=role,
        name=org_name,
        contact_name=user.full_name,
        contact_email=email,
        contact_phone="9876543210",
        max_capacity_portions=max_capacity if role == "ngo" else None,
        accepted_food_categories=["prepared_meal", "cooked_staples"],
        verification_status=verification_status,
        is_available=is_available,
    )
    session.add(org)
    session.flush()
    return user, org


def test_all_ten_tables_exist(app):
    inspector = inspect(db.engine)
    table_names = set(inspector.get_table_names())
    expected = {
        "users",
        "organisations",
        "addresses",
        "donations",
        "ngo_verification_documents",
        "matches",
        "collections",
        "voice_sessions",
        "notifications",
        "impact_records",
    }
    assert expected.issubset(table_names)


def test_health_endpoint_reports_connected_db(client):
    res = client.get("/health")
    assert res.status_code == 200
    payload = res.get_json()
    assert payload["status"] == "ok"
    assert payload["database"] == "connected"


def test_user_password_hashing_and_role_validation(db_session):
    user = User(full_name="Asha Rao", email="Asha@Example.com", role="donor")
    user.set_password("SecureFood99!")
    db_session.add(user)
    db_session.commit()

    assert user.email == "asha@example.com"
    assert user.password_hash != "SecureFood99!"
    assert user.check_password("SecureFood99!") is True
    assert user.check_password("WrongPassword") is False

    with pytest.raises(ValueError):
        user.set_password("short")
    with pytest.raises(ValueError):
        user.set_password("nouppercase1!")
    with pytest.raises(ValueError):
        user.set_password("NoSpecialChar1")
    with pytest.raises(ValueError):
        user.set_password("TooLongPassword12345!")

    with pytest.raises(ValueError):
        User(full_name="Bad Role", email="bad@example.com", role="superuser")


def test_only_verified_active_ngos_eligible_for_matching(db_session):
    _, approved_ngo = _create_user_and_org(
        db_session,
        email="ngo1@example.org",
        role="ngo",
        org_name="Approved Seva Trust",
        verification_status="approved",
        is_available=True,
    )
    _, pending_ngo = _create_user_and_org(
        db_session,
        email="ngo2@example.org",
        role="ngo",
        org_name="Pending Aid",
        verification_status="pending",
        is_available=True,
    )
    _, donor_org = _create_user_and_org(
        db_session,
        email="donor1@example.org",
        role="donor",
        org_name="Campus Canteen",
        verification_status="approved",
    )
    db_session.commit()

    eligible = Organisation.eligible_ngos_query().all()
    eligible_ids = {org.id for org in eligible}

    assert approved_ngo.id in eligible_ids
    assert pending_ngo.id not in eligible_ids
    assert donor_org.id not in eligible_ids
    assert approved_ngo.is_eligible_for_matching is True
    assert pending_ngo.is_eligible_for_matching is False


def test_address_privacy_and_internal_geocoding(db_session):
    _, donor = _create_user_and_org(
        db_session,
        email="canteen@example.org",
        role="donor",
        org_name="RV Canteen",
    )
    addr = Address(
        organisation_id=donor.id,
        building_or_org_name="RV Canteen Block B",
        street_address="8th Mile Mysore Road",
        area_locality="RV Vidyaniketan",
        landmark="Near Main Gate",
        city="Bengaluru",
        state="Karnataka",
        pin_code="560059",
        is_private=True,
    )
    addr.set_internal_coordinates(12.9237, 77.4987, provider="nominatim")
    db_session.add(addr)
    db_session.commit()

    public_view = addr.to_dict(include_private=False)
    assert "street_address" not in public_view
    assert "latitude" not in public_view
    assert public_view["city"] == "Bengaluru"

    authorised_view = addr.to_dict(include_private=True)
    assert authorised_view["street_address"] == "8th Mile Mysore Road"
    assert authorised_view["latitude"] == pytest.approx(12.9237)

    with pytest.raises(ValueError):
        addr.set_internal_coordinates(120.0, 77.0, provider="nominatim")


def test_donation_statuses_validation_and_transitions(db_session):
    _, donor = _create_user_and_org(
        db_session,
        email="bakery@example.org",
        role="donor",
        org_name="Sunrise Bakery",
    )
    addr = Address(
        organisation_id=donor.id,
        building_or_org_name="Sunrise Bakery",
        street_address="12 MG Road",
        area_locality="Indiranagar",
        city="Bengaluru",
        state="Karnataka",
        pin_code="560038",
    )
    db_session.add(addr)
    db_session.flush()

    assert len(DONATION_STATUSES) == 9

    donation = Donation(
        donor_org_id=donor.id,
        pickup_address_id=addr.id,
        food_name="Vegetable Pulao",
        food_category="prepared_meal",
        quantity=30,
        quantity_unit="portions",
        pickup_deadline=datetime.now(timezone.utc) + timedelta(hours=3),
        contact_name="Ramesh",
        contact_phone="9876500001",
    )
    db_session.add(donation)
    db_session.commit()

    assert donation.status == "Available"
    donation.transition_to("Matched")
    donation.transition_to("Accepted")
    assert donation.status == "Accepted"

    with pytest.raises(ValueError):
        donation.transition_to("Completed")  # Must go via Collected -> Distributed

    with pytest.raises(ValueError):
        Donation(
            donor_org_id=donor.id,
            pickup_address_id=addr.id,
            food_name="Rice",
            food_category="prepared_meal",
            quantity=0,
            quantity_unit="portions",
            pickup_deadline=datetime.now(timezone.utc) + timedelta(hours=2),
            contact_name="Ramesh",
            contact_phone="9876500001",
        )


def test_match_uniqueness_collection_otp_hashing_and_impact(db_session):
    donor_user, donor = _create_user_and_org(
        db_session, email="hotel@example.org", role="donor", org_name="Heritage Kitchen"
    )
    ngo_user, ngo = _create_user_and_org(
        db_session,
        email="ngo@example.org",
        role="ngo",
        org_name="Annapoorna Foundation",
        verification_status="approved",
    )
    addr = Address(
        organisation_id=donor.id,
        building_or_org_name="Heritage Kitchen",
        street_address="45 Residency Road",
        area_locality="Ashok Nagar",
        city="Bengaluru",
        state="Karnataka",
        pin_code="560025",
    )
    db_session.add(addr)
    db_session.flush()

    doc = NGOVerificationDocument(
        organisation_id=ngo.id,
        document_type="registration_certificate",
        original_filename="trust_cert.pdf",
        stored_filename="uuid-1234.pdf",
        mime_type="application/pdf",
        file_size_bytes=20480,
    )
    donation = Donation(
        donor_org_id=donor.id,
        pickup_address_id=addr.id,
        food_name="Prepared Rice & Dal",
        food_category="cooked_staples",
        quantity=40,
        quantity_unit="portions",
        pickup_deadline=datetime.now(timezone.utc) + timedelta(hours=4),
        contact_name="Suresh",
        contact_phone="9900011223",
    )
    db_session.add_all([doc, donation])
    db_session.flush()

    match = Match(
        donation_id=donation.id,
        ngo_org_id=ngo.id,
        score=92.5,
        distance_km=2.4,
        explanation_json={"distance": "2.4 km", "capacity_ok": True},
        rank_order=1,
        status="Accepted",
    )
    db_session.add(match)
    db_session.commit()

    donation_id = donation.id

    # Duplicate match for same donation + NGO must fail
    duplicate = Match(
        donation_id=donation_id,
        ngo_org_id=ngo.id,
        score=80.0,
        rank_order=2,
    )
    db_session.add(duplicate)
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    # Re-fetch committed records after rollback and test Collection OTP hashing
    donation = db_session.get(Donation, donation_id)
    match = db_session.query(Match).filter_by(donation_id=donation.id).first()

    collection = Collection(
        donation_id=donation.id,
        match_id=match.id,
        ngo_org_id=ngo.id,
        scheduled_pickup_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    collection.set_handover_otp(
        "482910", expires_at=datetime.now(timezone.utc) + timedelta(hours=2)
    )
    db_session.add(collection)
    db_session.commit()

    assert collection.handover_otp_hash != "482910"
    assert collection.verify_handover_otp("000000") is False
    assert collection.verify_handover_otp("482910") is True
    assert collection.otp_verified_at is not None

    # Expired OTP must fail
    collection.set_handover_otp(
        "112233", expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)
    )
    assert collection.verify_handover_otp("112233") is False

    notification = Notification(
        user_id=ngo_user.id,
        title="Pickup Scheduled",
        message="Handover OTP generated for Heritage Kitchen donation.",
        category="collection",
    )
    impact = ImpactRecord(
        donation_id=donation.id,
        donor_org_id=donor.id,
        ngo_org_id=ngo.id,
        actual_quantity=40,
        quantity_unit="portions",
        estimated_meals=40,
        estimated_value_inr=2000.0,
        estimation_methodology="1 portion = 1 meal; INR 50 conservative meal estimate",
        verified_completed=True,
    )
    db_session.add_all([notification, impact])
    db_session.commit()

    assert donor_user.id != ngo_user.id
    assert impact.verified_completed is True


def test_voice_session_never_stores_raw_audio_by_default(db_session):
    session_record = VoiceSession(
        channel="web_mic",
        language="kn",
        consent_given=True,
        transcript_json=[{"role": "user", "text": "30 portions rice available"}],
        extracted_fields_json={"food_name": "Rice", "quantity": 30},
        missing_fields_json=["pickup_deadline", "address"],
    )
    db_session.add(session_record)
    db_session.commit()

    assert session_record.raw_audio_retained is False
    with pytest.raises(ValueError):
        VoiceSession(channel="phone_call", language="hi", raw_audio_retained=True)
