"""Food donation lifecycle, validation, status transitions, and visibility rules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from database import db
from database.models import (
    Address,
    CREATION_CHANNELS,
    Donation,
    DonorProfile,
    FOOD_CATEGORIES,
    Match,
    MealClaim,
    NGOProfile,
    Notification,
    QUANTITY_UNITS,
    utc_now,
)
from modules.address_service import (
    LocationError,
    REQUIRED_ADDRESS_FIELDS,
    _validate_coordinates,
    geocode_address_fields,
    get_primary_address,
    haversine_distance_km,
    validate_postal_address,
)
from modules.food_safety import SAFETY_DISCLAIMER, assess_food_safety

EDITABLE_DONATION_STATUSES = {"Available", "Matched"}
CANCELLABLE_DONATION_STATUSES = {"Available", "Matched", "Accepted", "Collection Failed"}


class DonationError(Exception):
    """Domain error for donation validation, ownership, or transition failures."""

    def __init__(self, message: str, status_code: int = 400, code: str = "donation_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_datetime(raw_value: Any, field_name: str) -> datetime:
    if isinstance(raw_value, datetime):
        return _to_utc(raw_value)
    text = str(raw_value or "").strip()
    if not text:
        raise DonationError(f"{field_name} is required.", 422, "missing_datetime")
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise DonationError(
            f"{field_name} must be a valid ISO date/time (YYYY-MM-DDTHH:MM).",
            status_code=422,
            code="invalid_datetime",
        ) from exc
    return _to_utc(parsed)


def _parse_preparation_datetime(payload: dict) -> datetime | None:
    if payload.get("prepared_at"):
        return _parse_datetime(payload["prepared_at"], "prepared_at")

    prep_date = str(payload.get("prepared_date", "")).strip()
    prep_time = str(payload.get("prepared_time", "")).strip()
    if prep_time and ("T" in prep_time or "-" in prep_time):
        return _parse_datetime(prep_time, "prepared_time")
    if not prep_date and not prep_time:
        return None
    if not prep_date or not prep_time:
        raise DonationError(
            "Provide both prepared date and prepared time.",
            status_code=422,
            code="incomplete_prepared_time",
        )
    return _parse_datetime(f"{prep_date}T{prep_time}", "prepared_time")


def _resolve_pickup_address(donor_org, payload: dict) -> Address:
    """Resolve and validate the pickup address without trusting manual coordinates."""
    address_payload = payload.get("address")
    if address_payload is None and any(field in payload for field in REQUIRED_ADDRESS_FIELDS):
        address_payload = {
            field: payload.get(field)
            for field in (*REQUIRED_ADDRESS_FIELDS, "landmark", "country", "latitude", "longitude")
            if field in payload
        }

    if isinstance(address_payload, dict) and address_payload:
        try:
            cleaned = validate_postal_address(address_payload)
        except LocationError as err:
            raise DonationError(err.message, err.status_code, err.code) from err

        existing_addresses = Address.query.filter_by(organisation_id=donor_org.id).all()
        for existing in existing_addresses:
            if (
                existing.building_or_org_name == cleaned["building_or_org_name"]
                and existing.street_address == cleaned["street_address"]
                and existing.area_locality == cleaned["area_locality"]
                and (existing.landmark or None) == cleaned["landmark"]
                and existing.city == cleaned["city"]
                and existing.state == cleaned["state"]
                and existing.pin_code == cleaned["pin_code"]
                and (existing.country or "India") == cleaned["country"]
            ):
                return existing

        new_addr = Address(
            organisation_id=donor_org.id,
            building_or_org_name=str(cleaned["building_or_org_name"]),
            street_address=str(cleaned["street_address"]),
            area_locality=str(cleaned["area_locality"]),
            landmark=cleaned["landmark"],
            city=str(cleaned["city"]),
            state=str(cleaned["state"]),
            pin_code=str(cleaned["pin_code"]),
            country=str(cleaned["country"]),
            is_private=True,
        )
        geocode_result = geocode_address_fields(cleaned)
        if geocode_result["status"] == "resolved":
            new_addr.set_internal_coordinates(
                latitude=geocode_result["latitude"],
                longitude=geocode_result["longitude"],
                provider=geocode_result["provider"],
                formatted_address=geocode_result.get("formatted_address"),
            )
        else:
            new_addr.geocoding_status = geocode_result["status"]
            new_addr.geocoding_provider = geocode_result.get("provider")
            new_addr.geocoded_at = utc_now()

        db.session.add(new_addr)
        db.session.flush()
        return new_addr

    if payload.get("pickup_address_id"):
        try:
            address_id = int(payload["pickup_address_id"])
        except (TypeError, ValueError) as exc:
            raise DonationError("pickup_address_id must be an integer.", 400) from exc
        addr = db.session.get(Address, address_id)
        if addr is None or addr.organisation_id != donor_org.id:
            raise DonationError(
                "Pickup address not found for your organisation.",
                status_code=403,
                code="invalid_pickup_address",
            )
        return addr

    primary = get_primary_address(donor_org.id)
    if primary is None:
        raise DonationError(
            "A pickup postal address is required. Save your address on Locations & Map or enter it below.",
            status_code=422,
            code="pickup_address_required",
        )
    return primary


def expire_stale_donations(donations: list[Donation] | None = None) -> int:
    """Transition Available/Matched donations past pickup_deadline to Expired."""
    now = utc_now()
    candidates = (
        donations
        if donations is not None
        else Donation.query.filter(Donation.status.in_(("Available", "Matched"))).all()
    )
    expired_count = 0
    for donation in candidates:
        if donation.status in {"Available", "Matched"} and _to_utc(donation.pickup_deadline) <= now:
            donation.transition_to("Expired")
            donation.meal_claim_status = "expired"
            expired_count += 1
    if expired_count > 0:
        db.session.commit()
    return expired_count


def _can_view_private_details(donation: Donation, viewer_user) -> bool:
    if viewer_user is None or not getattr(viewer_user, "is_authenticated", False):
        return False
    if viewer_user.role == "admin":
        return True
    viewer_org = getattr(viewer_user, "organisation", None)
    if viewer_org is None:
        return False
    if viewer_user.role == "donor" and viewer_org.id == donation.donor_org_id:
        return True
    if viewer_user.role == "ngo":
        accepted_match = Match.query.filter_by(
            donation_id=donation.id, ngo_org_id=viewer_org.id, status="Accepted"
        ).first()
        if accepted_match is not None:
            return True
        active_claim = MealClaim.query.filter(
            MealClaim.donation_id == donation.id,
            MealClaim.ngo_org_id == viewer_org.id,
            MealClaim.claim_status.in_(("reserved", "picked_up")),
        ).first()
        return active_claim is not None
    return False


def serialize_donation(
    donation: Donation,
    *,
    viewer_user=None,
    viewer_ngo_address: Address | None = None,
) -> dict[str, Any]:
    """Serialize a Donation while protecting private donor details from unaccepted viewers."""
    include_private = _can_view_private_details(donation, viewer_user)
    pickup_addr = donation.pickup_address

    distance_km = None
    if (
        viewer_ngo_address is not None
        and pickup_addr is not None
        and viewer_ngo_address.geocoding_status == "resolved"
        and pickup_addr.geocoding_status == "resolved"
    ):
        distance_km = haversine_distance_km(
            viewer_ngo_address.latitude,
            viewer_ngo_address.longitude,
            pickup_addr.latitude,
            pickup_addr.longitude,
        )

    donor_org = donation.donor_organisation
    total_meals = donation.total_meals if donation.total_meals is not None else max(1, int(round(donation.quantity)))
    remaining_meals = donation.remaining_meals if donation.remaining_meals is not None else total_meals
    active_claims = [
        {
            "id": c.id,
            "ngo_org_id": c.ngo_org_id,
            "ngo_name": c.ngo_organisation.name if c.ngo_organisation else "Verified NGO",
            "claimed_meals": c.claimed_meals,
            "claim_status": c.claim_status,
            "claimed_at": c.claimed_at.isoformat() if c.claimed_at else None,
        }
        for c in donation.meal_claims
        if c.claim_status != "cancelled"
    ]
    claimed_meals_total = sum(c["claimed_meals"] for c in active_claims)

    return {
        "id": donation.id,
        "food_name": donation.food_name,
        "food_category": donation.food_category,
        "description": donation.description,
        "quantity": donation.quantity,
        "quantity_unit": donation.quantity_unit,
        "total_meals": total_meals,
        "remaining_meals": remaining_meals,
        "claimed_meals": claimed_meals_total,
        "meal_claim_status": donation.meal_claim_status or "available",
        "meal_claims": active_claims if include_private else [],
        "storage_conditions": donation.storage_conditions,
        "pickup_deadline": donation.pickup_deadline.isoformat() if donation.pickup_deadline else None,
        "additional_instructions": donation.additional_instructions,
        "pincode": donation.pincode or (pickup_addr.pin_code if pickup_addr else None),
        "landmark_notes": donation.landmark_notes if include_private else None,
        "latitude": donation.latitude if include_private else None,
        "longitude": donation.longitude if include_private else None,
        "formatted_address": donation.formatted_address if include_private else None,
        "status": donation.status,
        "can_edit": donation.status in EDITABLE_DONATION_STATUSES,
        "can_cancel": donation.status in CANCELLABLE_DONATION_STATUSES,
        "created_via": donation.created_via,
        "created_at": donation.created_at.isoformat() if donation.created_at else None,
        "updated_at": donation.updated_at.isoformat() if donation.updated_at else None,
        "donor_organisation": {
            "id": donor_org.id if donor_org else None,
            "name": donor_org.name if (donor_org and include_private) else "Verified Food Donor",
            "donor_category": donor_org.donor_category if donor_org else None,
        },
        "contact_name": donation.contact_name if include_private else None,
        "contact_phone": donation.contact_phone if include_private else None,
        "pickup_address": pickup_addr.to_dict(include_private=include_private) if pickup_addr else None,
        "approximate_distance_km": distance_km,
        "distance_note": (
            "Approximate straight-line distance (Haversine); actual road travel distance may differ."
            if distance_km is not None
            else None
        ),
        "safety_assessment": {
            "needs_human_review": donation.needs_human_review,
            "warnings": donation.safety_warnings_json or [],
            "safety_disclaimer": SAFETY_DISCLAIMER,
        },
    }


def create_donation(user, payload: dict) -> Donation:
    """Validate and create a surplus food donation for the logged-in donor's organisation."""
    if not getattr(user, "is_authenticated", False) or user.role != "donor":
        raise DonationError("Only authenticated donors can create donations.", 403, "forbidden")

    donor_org = user.organisation
    if donor_org is None or donor_org.org_type != "donor":
        raise DonationError("A donor organisation profile is required.", 400, "donor_org_required")

    # Enforce approval gate for verification-gated DonorProfile accounts
    donor_profile = DonorProfile.query.filter_by(user_id=user.id).first()
    if donor_profile is not None and donor_profile.verification_status != "approved":
        raise DonationError(
            "Your donor account is awaiting administrator verification before posting surplus meals.",
            status_code=403,
            code="donor_not_verified",
        )

    if not isinstance(payload, dict):
        raise DonationError("Donation payload must be a JSON object or form data.", 400)

    # Prevent creating donations on behalf of another organisation
    if payload.get("donor_org_id") not in (None, ""):
        try:
            requested_org_id = int(payload["donor_org_id"])
        except (TypeError, ValueError) as exc:
            raise DonationError("donor_org_id must be an integer.", 400) from exc
        if requested_org_id != donor_org.id:
            raise DonationError(
                "You cannot create donations for another organisation.",
                status_code=403,
                code="cross_org_forbidden",
            )

    food_name = str(payload.get("food_name", "")).strip()
    food_category = str(payload.get("food_category", "")).strip()
    quantity_unit = str(payload.get("quantity_unit", "")).strip()
    if not food_name or not food_category or not quantity_unit:
        raise DonationError(
            "food_name, food_category, and quantity_unit are required.",
            status_code=422,
            code="missing_fields",
        )
    if food_category not in FOOD_CATEGORIES:
        raise DonationError(
            f"food_category must be one of {', '.join(FOOD_CATEGORIES)}.",
            status_code=422,
            code="invalid_food_category",
        )
    if quantity_unit not in QUANTITY_UNITS:
        raise DonationError(
            f"quantity_unit must be one of {', '.join(QUANTITY_UNITS)}.",
            status_code=422,
            code="invalid_quantity_unit",
        )

    try:
        quantity = float(payload.get("quantity"))
    except (TypeError, ValueError) as exc:
        raise DonationError("Quantity must be a valid positive number.", 422, "invalid_quantity") from exc
    if quantity <= 0:
        raise DonationError("Quantity must be greater than zero.", 422, "invalid_quantity")

    now = utc_now()
    pickup_deadline = _parse_datetime(payload.get("pickup_deadline"), "pickup_deadline")
    if pickup_deadline <= now:
        raise DonationError(
            "Pickup deadline must be in the future.",
            status_code=422,
            code="invalid_pickup_deadline",
        )

    total_meals_raw = payload.get("total_meals")
    if total_meals_raw not in (None, ""):
        try:
            total_meals = int(total_meals_raw)
        except (TypeError, ValueError) as exc:
            raise DonationError("total_meals must be a positive whole number.", 422) from exc
        if total_meals <= 0:
            raise DonationError("total_meals must be greater than zero.", 422)
    else:
        total_meals = max(1, int(round(quantity)))

    lat_val = None
    lon_val = None
    accuracy_val = None
    if payload.get("latitude") not in (None, "") or payload.get("longitude") not in (None, ""):
        try:
            lat_val, lon_val = _validate_coordinates(payload.get("latitude"), payload.get("longitude"))
        except LocationError as err:
            raise DonationError(err.message, err.status_code, err.code) from err
        if abs(lat_val) < 0.0001 and abs(lon_val) < 0.0001:
            raise DonationError("Invalid (0, 0) coordinates rejected.", 422, "invalid_coordinates")
    if payload.get("location_accuracy_meters") not in (None, ""):
        try:
            accuracy_val = float(payload["location_accuracy_meters"])
        except (TypeError, ValueError):
            accuracy_val = None

    created_via = str(payload.get("created_via", "web_form")).strip() or "web_form"
    if created_via not in CREATION_CHANNELS:
        raise DonationError("Unsupported creation channel.", 400, "invalid_channel")

    storage_conditions = str(payload.get("storage_conditions", "")).strip() or None
    description = str(payload.get("description", "")).strip() or None
    additional_instructions = str(payload.get("additional_instructions", "")).strip() or None
    contact_name = str(payload.get("contact_name") or donor_org.contact_name).strip()
    contact_phone = str(payload.get("contact_phone") or donor_org.contact_phone).strip()

    try:
        pickup_address = _resolve_pickup_address(donor_org, payload)
        safety = assess_food_safety(
            food_category=food_category,
            storage_conditions=storage_conditions,
            now=now,
        )

        donation = Donation(
            donor_org_id=donor_org.id,
            pickup_address_id=pickup_address.id,
            food_name=food_name,
            food_category=food_category,
            description=description,
            quantity=quantity,
            quantity_unit=quantity_unit,
            total_meals=total_meals,
            remaining_meals=total_meals,
            meal_claim_status="available",
            storage_conditions=storage_conditions,
            pickup_deadline=pickup_deadline,
            additional_instructions=additional_instructions,
            latitude=lat_val if lat_val is not None else pickup_address.latitude,
            longitude=lon_val if lon_val is not None else pickup_address.longitude,
            formatted_address=str(payload.get("formatted_address") or pickup_address.formatted_address or "").strip() or None,
            pincode=str(payload.get("pincode") or pickup_address.pin_code or "").strip() or None,
            landmark_notes=str(payload.get("landmark_notes") or pickup_address.landmark or "").strip() or None,
            location_accuracy_meters=accuracy_val,
            contact_name=contact_name,
            contact_phone=contact_phone,
            status="Available",
            needs_human_review=safety["needs_human_review"],
            safety_warnings_json=safety["warnings"],
            created_via=created_via,
        )
        db.session.add(donation)
        db.session.commit()
        return donation
    except DonationError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        raise DonationError(str(exc), 422, "validation_error") from exc
    except Exception as exc:
        db.session.rollback()
        raise DonationError("Unable to create donation.", 500, "creation_failed") from exc


def _get_owned_or_admin_donation(user, donation_id: int) -> Donation:
    donation = db.session.get(Donation, donation_id)
    if donation is None:
        raise DonationError("Donation not found.", 404, "not_found")
    expire_stale_donations([donation])

    if user.role == "admin":
        return donation
    org = getattr(user, "organisation", None)
    if user.role == "donor" and org is not None and donation.donor_org_id == org.id:
        return donation
    raise DonationError(
        "You do not have permission to modify this donation.",
        status_code=403,
        code="forbidden",
    )


def update_donation(user, donation_id: int, payload: dict) -> Donation:
    """Update eligible fields on an Available/Matched donation without direct status overrides."""
    donation = _get_owned_or_admin_donation(user, donation_id)

    if donation.status not in EDITABLE_DONATION_STATUSES:
        raise DonationError(
            f"Donations in '{donation.status}' state can no longer be edited.",
            status_code=409,
            code="donation_not_editable",
        )

    if not isinstance(payload, dict):
        raise DonationError("Update payload must be JSON or form data.", 400)

    if "status" in payload and payload["status"] != donation.status:
        raise DonationError(
            "Arbitrary status updates are not allowed; use lifecycle workflow actions.",
            status_code=400,
            code="status_override_forbidden",
        )

    if payload.get("donor_org_id") not in (None, ""):
        try:
            requested_org_id = int(payload["donor_org_id"])
        except (TypeError, ValueError) as exc:
            raise DonationError("donor_org_id must be an integer.", 400) from exc
        if requested_org_id != donation.donor_org_id:
            raise DonationError("Cannot reassign donation to another organisation.", 403)

    now = utc_now()
    if "food_name" in payload:
        name = str(payload["food_name"] or "").strip()
        if not name:
            raise DonationError("food_name cannot be empty.", 422)
        donation.food_name = name

    if "food_category" in payload:
        cat = str(payload["food_category"] or "").strip()
        if cat not in FOOD_CATEGORIES:
            raise DonationError(f"food_category must be one of {', '.join(FOOD_CATEGORIES)}.", 422)
        donation.food_category = cat

    if "description" in payload:
        donation.description = str(payload["description"] or "").strip() or None

    if "quantity" in payload:
        try:
            qty = float(payload["quantity"])
        except (TypeError, ValueError) as exc:
            raise DonationError("Quantity must be a valid positive number.", 422) from exc
        if qty <= 0:
            raise DonationError("Quantity must be greater than zero.", 422)
        donation.quantity = qty

    if "quantity_unit" in payload:
        unit = str(payload["quantity_unit"] or "").strip()
        if unit not in QUANTITY_UNITS:
            raise DonationError(f"quantity_unit must be one of {', '.join(QUANTITY_UNITS)}.", 422)
        donation.quantity_unit = unit

    if "pickup_deadline" in payload:
        new_deadline = _parse_datetime(payload["pickup_deadline"], "pickup_deadline")
        if new_deadline <= now:
            raise DonationError("Pickup deadline must be in the future.", 422)
        donation.pickup_deadline = new_deadline

    for field in (
        "storage_conditions",
        "additional_instructions",
    ):
        if field in payload:
            setattr(donation, field, str(payload[field] or "").strip() or None)

    for req_field in ("contact_name", "contact_phone"):
        if req_field in payload:
            val = str(payload[req_field] or "").strip()
            if not val:
                raise DonationError(f"{req_field} cannot be empty.", 422)
            setattr(donation, req_field, val)

    safety = assess_food_safety(
        food_category=donation.food_category,
        storage_conditions=donation.storage_conditions,
        now=now,
    )
    donation.needs_human_review = safety["needs_human_review"]
    donation.safety_warnings_json = safety["warnings"]

    db.session.commit()
    return donation


def cancel_donation(user, donation_id: int) -> Donation:
    """Cancel an eligible donation using validated status transitions."""
    donation = _get_owned_or_admin_donation(user, donation_id)
    if donation.status not in CANCELLABLE_DONATION_STATUSES:
        raise DonationError(
            f"Cannot cancel a donation in '{donation.status}' status.",
            status_code=409,
            code="donation_not_cancellable",
        )
    donation.transition_to("Cancelled")
    db.session.commit()
    return donation


def list_donations_for_user(
    user,
    *,
    status_filter: str | None = None,
) -> tuple[list[Donation], Address | None]:
    """List donations scoped strictly by the viewer's role and NGO verification."""
    expire_stale_donations()

    if user.role == "admin":
        query = Donation.query
        if status_filter:
            query = query.filter_by(status=status_filter)
        return query.order_by(Donation.created_at.desc()).all(), None

    org = getattr(user, "organisation", None)
    if org is None:
        return [], None

    if user.role == "donor":
        query = Donation.query.filter_by(donor_org_id=org.id)
        if status_filter:
            query = query.filter_by(status=status_filter)
        return query.order_by(Donation.created_at.desc()).all(), None

    if user.role == "ngo":
        if not org.is_eligible_for_matching:
            raise DonationError(
                "Only verified, active NGOs can view available surplus donations.",
                status_code=403,
                code="ngo_not_verified",
            )
        ngo_addr = get_primary_address(org.id)
        donations = (
            Donation.query.filter(Donation.status.in_(("Available", "Matched")))
            .order_by(Donation.pickup_deadline.asc())
            .all()
        )
        return donations, ngo_addr

    return [], None


def get_donation_for_user(user, donation_id: int) -> tuple[Donation, Address | None]:
    """Fetch a single donation if the user is authorised to view it."""
    donation = db.session.get(Donation, donation_id)
    if donation is None:
        raise DonationError("Donation not found.", 404, "not_found")
    expire_stale_donations([donation])

    if user.role == "admin":
        return donation, None

    org = getattr(user, "organisation", None)
    if user.role == "donor" and org is not None and donation.donor_org_id == org.id:
        return donation, None

    if user.role == "ngo" and org is not None:
        if not org.is_eligible_for_matching:
            raise DonationError(
                "Only verified, active NGOs can view donation details.",
                status_code=403,
                code="ngo_not_verified",
            )
        accepted = Match.query.filter_by(
            donation_id=donation.id, ngo_org_id=org.id, status="Accepted"
        ).first()
        if donation.status in {"Available", "Matched"} or accepted is not None:
            return donation, get_primary_address(org.id)

    raise DonationError(
        "You are not authorised to view this donation.",
        status_code=403,
        code="forbidden",
    )


def get_donor_dashboard_summary(donor_org_id: int) -> dict[str, Any]:
    """Return real database counts and recent activity for the donor dashboard."""
    org_donations = (
        Donation.query.filter_by(donor_org_id=donor_org_id)
        .order_by(Donation.created_at.desc())
        .all()
    )
    expire_stale_donations(org_donations)

    return {
        "total_donations": len(org_donations),
        "available_donations": sum(
            1 for d in org_donations if d.status in {"Available", "Matched"}
        ),
        "accepted_donations": sum(1 for d in org_donations if d.status == "Accepted"),
        "completed_donations": sum(1 for d in org_donations if d.status == "Completed"),
        "recent_donations": org_donations[:10],
    }


def claim_partial_meals(ngo_user, donation_id: int, meals_requested: Any) -> tuple[Donation, MealClaim]:
    """Atomically claim a partial or full meal allocation from a surplus donation batch."""
    if not getattr(ngo_user, "is_authenticated", False) or ngo_user.role != "ngo":
        raise DonationError("Only verified NGOs can claim surplus meals.", 403, "forbidden")

    org = ngo_user.organisation
    if org is None or not org.is_eligible_for_matching:
        raise DonationError(
            "Only verified, active NGOs can claim surplus meals.",
            status_code=403,
            code="ngo_not_verified",
        )

    try:
        req_meals = int(meals_requested)
    except (TypeError, ValueError) as exc:
        raise DonationError("meals_requested must be a whole number.", 422, "invalid_meals_requested") from exc
    if req_meals < 1:
        raise DonationError("meals_requested must be at least 1.", 422, "invalid_meals_requested")

    donation = db.session.get(Donation, donation_id)
    if donation is None:
        raise DonationError("Donation not found.", 404, "not_found")
    expire_stale_donations([donation])

    if donation.status in {"Expired", "Cancelled", "Completed"} or donation.meal_claim_status in {"fully_claimed", "expired"}:
        raise DonationError(
            "This donation is no longer available for claiming.",
            status_code=409,
            code="donation_unavailable",
        )

    if donation.total_meals is None:
        donation.total_meals = max(1, int(round(donation.quantity)))
    if donation.remaining_meals is None:
        donation.remaining_meals = donation.total_meals
    db.session.flush()

    if req_meals > donation.remaining_meals:
        raise DonationError(
            f"Only {donation.remaining_meals} meal(s) remaining in this batch.",
            status_code=409,
            code="insufficient_remaining_meals",
        )

    # Atomic conditional update prevents concurrent NGO claims from overselling meals
    updated = (
        db.session.query(Donation)
        .filter(
            Donation.id == donation.id,
            Donation.remaining_meals >= req_meals,
            Donation.meal_claim_status.in_(("available", "partially_claimed")),
        )
        .update(
            {
                Donation.remaining_meals: Donation.remaining_meals - req_meals,
            },
            synchronize_session=False,
        )
    )
    if updated == 0:
        db.session.rollback()
        raise DonationError(
            "Requested meals are no longer available; please refresh remaining count.",
            status_code=409,
            code="concurrent_claim_conflict",
        )

    db.session.expire(donation)
    donation = db.session.get(Donation, donation_id)
    donation.meal_claim_status = (
        "fully_claimed" if (donation.remaining_meals or 0) == 0 else "partially_claimed"
    )

    ngo_profile = NGOProfile.query.filter_by(organisation_id=org.id).first()
    claim = MealClaim(
        donation_id=donation.id,
        ngo_org_id=org.id,
        ngo_profile_id=ngo_profile.id if ngo_profile else None,
        claimed_meals=req_meals,
        claim_status="reserved",
    )
    db.session.add(claim)

    if donation.donor_organisation and donation.donor_organisation.user_id:
        db.session.add(
            Notification(
                user_id=donation.donor_organisation.user_id,
                title="Meals Claimed From Batch",
                message=(
                    f"{org.name} claimed {req_meals} meal(s) from '{donation.food_name}'. "
                    f"{donation.remaining_meals} meal(s) remaining."
                ),
                category="matching",
                related_entity_type="donation",
                related_entity_id=donation.id,
            )
        )

    db.session.commit()
    return donation, claim


def cancel_meal_claim(ngo_user, claim_id: int) -> tuple[Donation, MealClaim]:
    """Release a reserved meal claim back into the donation's remaining_meals pool."""
    if not getattr(ngo_user, "is_authenticated", False) or ngo_user.role != "ngo":
        raise DonationError("Only NGOs can cancel meal claims.", 403, "forbidden")

    org = ngo_user.organisation
    claim = db.session.get(MealClaim, claim_id)
    if claim is None:
        raise DonationError("Claim not found.", 404, "not_found")
    if org is None or claim.ngo_org_id != org.id:
        raise DonationError("You cannot cancel another NGO's meal claim.", 403, "forbidden")
    if claim.claim_status != "reserved":
        raise DonationError(
            f"Cannot cancel claim in '{claim.claim_status}' status.",
            status_code=409,
            code="claim_not_cancellable",
        )

    donation = claim.donation
    total_meals = donation.total_meals or max(1, int(round(donation.quantity)))
    new_remaining = min(total_meals, (donation.remaining_meals or 0) + claim.claimed_meals)
    donation.remaining_meals = new_remaining
    donation.meal_claim_status = (
        "available" if new_remaining >= total_meals else "partially_claimed"
    )
    claim.claim_status = "cancelled"
    db.session.commit()
    return donation, claim
