"""Collection lifecycle, pickup scheduling, hashed OTP handover, distribution, and ImpactRecord creation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import secrets
from typing import Any

from flask import current_app

from database import db
from database.models import Collection, Donation, ImpactRecord, Match, utc_now
from modules.ngo_verification import NGOVerificationError, require_verified_ngo
from modules.notifications import create_notification

MEAL_CONVERSION_FACTORS = {
    "portions": 1.0,
    "kg": 3.0,
    "litres": 3.0,
    "boxes": 5.0,
    "packets": 1.0,
    "trays": 10.0,
}

ESTIMATED_INR_PER_MEAL = 50.0


class CollectionError(Exception):
    """Domain error for pickup scheduling, OTP verification, distribution, or permissions."""

    def __init__(self, message: str, status_code: int = 400, code: str = "collection_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_optional_datetime(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return _to_utc(raw)
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise CollectionError("scheduled_pickup_at must be a valid ISO date/time.", 422, "invalid_datetime") from exc
    return _to_utc(parsed)


def _authorize_collection_party(user, collection: Collection, *, require_ngo_only: bool = False) -> str:
    """Verify caller is authorised (verified NGO assigned, donor owner, or admin)."""
    if not getattr(user, "is_authenticated", False):
        raise CollectionError("Authentication required.", 401, "unauthorized")

    if user.role == "admin":
        return "admin"

    if user.role == "ngo":
        try:
            ngo_org = require_verified_ngo(user)
        except NGOVerificationError as err:
            raise CollectionError(err.message, err.status_code, err.code) from err
        if collection.ngo_org_id != ngo_org.id:
            raise CollectionError("You are not assigned to this collection.", 403, "forbidden")
        return "ngo"

    if require_ngo_only:
        raise CollectionError("Only the assigned verified NGO or admin can confirm distribution.", 403, "forbidden")

    org = getattr(user, "organisation", None)
    donation = collection.donation
    if user.role == "donor" and org is not None and donation is not None and donation.donor_org_id == org.id:
        return "donor"

    raise CollectionError("You do not have permission to access this collection.", 403, "forbidden")


def get_collection_for_user(user, collection_id: int) -> Collection:
    collection = db.session.get(Collection, collection_id)
    if collection is None:
        raise CollectionError("Collection record not found.", 404, "not_found")
    _authorize_collection_party(user, collection)
    return collection


def get_collection_by_donation(user, donation_id: int) -> Collection:
    collection = Collection.query.filter_by(donation_id=donation_id).first()
    if collection is None:
        raise CollectionError("No collection exists for this donation yet.", 404, "not_found")
    _authorize_collection_party(user, collection)
    return collection


def list_collections_for_user(user) -> list[Collection]:
    if user.role == "admin":
        return Collection.query.order_by(Collection.created_at.desc()).all()
    if user.role == "ngo":
        try:
            ngo_org = require_verified_ngo(user)
        except NGOVerificationError as err:
            raise CollectionError(err.message, err.status_code, err.code) from err
        return Collection.query.filter_by(ngo_org_id=ngo_org.id).order_by(Collection.created_at.desc()).all()
    if user.role == "donor" and user.organisation is not None:
        return (
            Collection.query.join(Donation, Collection.donation_id == Donation.id)
            .filter(Donation.donor_org_id == user.organisation.id)
            .order_by(Collection.created_at.desc())
            .all()
        )
    return []


def schedule_pickup_and_generate_otp(
    user,
    *,
    collection_id: int,
    scheduled_pickup_at: Any = None,
    notes: str | None = None,
    generate_otp: bool = True,
) -> tuple[Collection, str | None]:
    """Schedule or update pickup time and optionally generate a hashed handover OTP."""
    collection = get_collection_for_user(user, collection_id)
    donation = collection.donation
    if donation is None or donation.status != "Accepted":
        raise CollectionError(
            "Pickup scheduling is only allowed when the donation is in 'Accepted' state.",
            status_code=409,
            code="invalid_donation_state",
        )
    if collection.status not in {"Scheduled", "OTP_Pending"}:
        raise CollectionError(
            f"Cannot update pickup schedule in '{collection.status}' state.",
            status_code=409,
            code="invalid_collection_state",
        )

    is_reschedule = collection.scheduled_pickup_at is not None and scheduled_pickup_at is not None
    parsed_time = _parse_optional_datetime(scheduled_pickup_at)
    if parsed_time is not None:
        if parsed_time > _to_utc(donation.pickup_deadline):
            raise CollectionError(
                "Scheduled pickup time cannot be later than the donation pickup deadline.",
                status_code=422,
                code="invalid_pickup_time",
            )
        collection.scheduled_pickup_at = parsed_time
    elif collection.scheduled_pickup_at is None:
        collection.scheduled_pickup_at = utc_now() + timedelta(minutes=30)

    if notes is not None:
        collection.notes = str(notes).strip() or None

    raw_otp: str | None = None
    if generate_otp:
        raw_otp = f"{100000 + secrets.randbelow(900000)}"
        expiry_minutes = int(current_app.config.get("OTP_EXPIRY_MINUTES", 120))
        collection.set_handover_otp(
            raw_otp,
            expires_at=utc_now() + timedelta(minutes=expiry_minutes),
        )
        collection.status = "OTP_Pending"

    donor_org = donation.donor_organisation
    ngo_org = collection.ngo_organisation
    notif_title = "Pickup Time Updated" if is_reschedule else "Pickup Scheduled"
    notif_msg = (
        f"Pickup for '{donation.food_name}' is scheduled for "
        f"{collection.scheduled_pickup_at.strftime('%Y-%m-%d %H:%M UTC')}."
    )
    if donor_org is not None:
        create_notification(
            user_id=donor_org.user_id,
            title=notif_title,
            message=notif_msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )
    if ngo_org is not None:
        create_notification(
            user_id=ngo_org.user_id,
            title=notif_title,
            message=notif_msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )

    db.session.commit()
    return collection, raw_otp


def verify_otp_and_collect(
    user,
    *,
    collection_id: int,
    raw_otp: str,
    collected_quantity: float | None = None,
    notes: str | None = None,
) -> Collection:
    """Verify hashed OTP on the backend and mark donation Collected (never certifies food safety)."""
    collection = get_collection_for_user(user, collection_id)
    donation = collection.donation
    if donation is None:
        raise CollectionError("Related donation not found.", 404)

    if collection.status == "Collected" or collection.otp_verified_at is not None:
        raise CollectionError(
            "Handover OTP has already been used and collection is already confirmed.",
            status_code=409,
            code="otp_already_used",
        )
    if collection.status not in {"Scheduled", "OTP_Pending"} or donation.status != "Accepted":
        raise CollectionError(
            f"Collection cannot be verified in status '{collection.status}'.",
            status_code=409,
            code="invalid_collection_state",
        )

    max_attempts = int(current_app.config.get("OTP_MAX_ATTEMPTS", 5))
    if not collection.handover_otp_hash or not collection.otp_expires_at:
        raise CollectionError("No active handover OTP has been generated yet.", 409, "otp_missing")

    now = utc_now()
    if collection.otp_attempts >= max_attempts:
        raise CollectionError("Maximum OTP verification attempts exceeded. Generate a new OTP.", 403, "otp_locked")
    if now > _to_utc(collection.otp_expires_at):
        raise CollectionError("Handover OTP has expired. Generate a new OTP.", 410, "otp_expired")

    verified = collection.verify_handover_otp(raw_otp, max_attempts=max_attempts, now=now)
    if not verified:
        db.session.commit()  # persist incremented attempt counter
        raise CollectionError("Invalid handover OTP.", 400, "invalid_otp")

    qty = float(collected_quantity) if collected_quantity is not None else float(donation.quantity)
    if qty <= 0 or qty > float(donation.quantity) * 1.25:
        raise CollectionError(
            "Collected quantity must be positive and consistent with the donation.",
            status_code=422,
            code="invalid_collected_quantity",
        )

    collection.status = "Collected"
    collection.collected_at = now
    collection.handover_confirmed_by_user_id = user.id
    collection.collected_quantity = round(qty, 2)
    if notes is not None:
        collection.notes = str(notes).strip() or collection.notes

    donation.transition_to("Collected")

    msg = (
        f"'{donation.food_name}' ({collection.collected_quantity} {donation.quantity_unit}) "
        "was marked Collected after OTP handover verification. Note: OTP confirms handover only, not food safety."
    )
    if donation.donor_organisation:
        create_notification(
            user_id=donation.donor_organisation.user_id,
            title="Food Collected",
            message=msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )
    if collection.ngo_organisation:
        create_notification(
            user_id=collection.ngo_organisation.user_id,
            title="Handover Confirmed",
            message=msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )

    db.session.commit()
    return collection


def record_collection_failure(user, *, collection_id: int, reason: str) -> Collection:
    """Record a failed pickup with mandatory reason and transition statuses consistently."""
    collection = get_collection_for_user(user, collection_id)
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise CollectionError("A failure reason is required.", 422, "reason_required")

    if collection.status in {"Distributed", "Completed", "Cancelled", "Failed"}:
        raise CollectionError(
            f"Cannot mark collection failed from '{collection.status}' state.",
            status_code=409,
            code="invalid_collection_state",
        )

    donation = collection.donation
    if donation is None or donation.status not in {"Accepted", "Collected"}:
        raise CollectionError("Donation is not in a fail-eligible collection state.", 409)

    collection.status = "Failed"
    collection.failure_reason = cleaned_reason[:255]
    donation.transition_to("Collection Failed")

    msg = f"Collection failed for '{donation.food_name}'. Reason: {collection.failure_reason}."
    if donation.donor_organisation:
        create_notification(
            user_id=donation.donor_organisation.user_id,
            title="Collection Failed",
            message=msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )
    if collection.ngo_organisation:
        create_notification(
            user_id=collection.ngo_organisation.user_id,
            title="Collection Failed",
            message=msg,
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )

    db.session.commit()
    return collection


def confirm_distribution_and_complete(
    user,
    *,
    collection_id: int,
    distributed_quantity: float,
    notes: str | None = None,
    mark_completed: bool = True,
) -> tuple[Collection, ImpactRecord | None]:
    """Record distributed quantity (<= collected), complete donation, and store ImpactRecord."""
    collection = db.session.get(Collection, collection_id)
    if collection is None:
        raise CollectionError("Collection record not found.", 404, "not_found")
    _authorize_collection_party(user, collection, require_ngo_only=True)

    donation = collection.donation
    if donation is None or collection.status != "Collected" or donation.status != "Collected":
        raise CollectionError(
            "Distribution can only be confirmed after the donation has been Collected via OTP handover.",
            status_code=409,
            code="must_be_collected_first",
        )

    try:
        dist_qty = float(distributed_quantity)
    except (TypeError, ValueError) as exc:
        raise CollectionError("distributed_quantity must be a positive number.", 422) from exc

    collected_qty = float(collection.collected_quantity or donation.quantity)
    if dist_qty <= 0:
        raise CollectionError("distributed_quantity must be greater than zero.", 422, "invalid_quantity")
    if dist_qty > collected_qty:
        raise CollectionError(
            f"Distributed quantity ({dist_qty}) cannot exceed collected quantity ({collected_qty}).",
            status_code=422,
            code="exceeds_collected_quantity",
        )

    now = utc_now()
    remaining_qty = round(max(0.0, collected_qty - dist_qty), 2)
    collection.distributed_quantity = round(dist_qty, 2)
    collection.remaining_quantity = remaining_qty
    collection.distributed_at = now
    collection.distribution_confirmed_by_user_id = user.id
    if notes is not None:
        collection.notes = str(notes).strip() or collection.notes

    collection.status = "Distributed"
    donation.transition_to("Distributed")

    impact: ImpactRecord | None = None
    if mark_completed:
        collection.status = "Completed"
        collection.completed_at = now
        donation.transition_to("Completed")

        factor = MEAL_CONVERSION_FACTORS.get(donation.quantity_unit, 1.0)
        est_meals = int(round(dist_qty * factor))
        est_value = round(est_meals * ESTIMATED_INR_PER_MEAL, 2)
        methodology = (
            f"Estimate only: {dist_qty} {donation.quantity_unit} * {factor} meals/{donation.quantity_unit}; "
            f"INR {ESTIMATED_INR_PER_MEAL:.0f}/meal conservative benchmark."
        )

        impact = ImpactRecord.query.filter_by(donation_id=donation.id).first()
        if impact is None:
            impact = ImpactRecord(
                donation_id=donation.id,
                donor_org_id=donation.donor_org_id,
                ngo_org_id=collection.ngo_org_id,
                actual_quantity=dist_qty,
                quantity_unit=donation.quantity_unit,
                estimated_meals=est_meals,
                estimated_value_inr=est_value,
                estimation_methodology=methodology,
                verified_completed=True,
                recorded_at=now,
            )
            db.session.add(impact)

    if donation.donor_organisation:
        create_notification(
            user_id=donation.donor_organisation.user_id,
            title="Donation Completed" if mark_completed else "Food Distributed",
            message=(
                f"{dist_qty} {donation.quantity_unit} of '{donation.food_name}' was distributed "
                f"(remaining/unallocated: {remaining_qty} {donation.quantity_unit})."
            ),
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )
    if collection.ngo_organisation:
        create_notification(
            user_id=collection.ngo_organisation.user_id,
            title="Distribution Recorded",
            message=(
                f"Distribution confirmed for '{donation.food_name}': "
                f"{dist_qty} {donation.quantity_unit} distributed."
            ),
            category="collection",
            related_entity_type="donation",
            related_entity_id=donation.id,
        )

    db.session.commit()
    return collection, impact


def serialize_collection(collection: Collection) -> dict[str, Any]:
    """Serialize a Collection safely without ever exposing handover_otp_hash."""
    donation = collection.donation
    ngo = collection.ngo_organisation
    return {
        "id": collection.id,
        "donation_id": collection.donation_id,
        "match_id": collection.match_id,
        "ngo_org_id": collection.ngo_org_id,
        "ngo_name": ngo.name if ngo else None,
        "food_name": donation.food_name if donation else None,
        "donation_status": donation.status if donation else None,
        "quantity": donation.quantity if donation else None,
        "quantity_unit": donation.quantity_unit if donation else None,
        "status": collection.status,
        "scheduled_pickup_at": collection.scheduled_pickup_at.isoformat() if collection.scheduled_pickup_at else None,
        "otp_active": bool(collection.handover_otp_hash and collection.otp_verified_at is None),
        "otp_verified_at": collection.otp_verified_at.isoformat() if collection.otp_verified_at else None,
        "handover_confirmed_by_user_id": collection.handover_confirmed_by_user_id,
        "collected_quantity": collection.collected_quantity,
        "collected_at": collection.collected_at.isoformat() if collection.collected_at else None,
        "distributed_quantity": collection.distributed_quantity,
        "remaining_quantity": collection.remaining_quantity,
        "distributed_at": collection.distributed_at.isoformat() if collection.distributed_at else None,
        "distribution_confirmed_by_user_id": collection.distribution_confirmed_by_user_id,
        "completed_at": collection.completed_at.isoformat() if collection.completed_at else None,
        "failure_reason": collection.failure_reason,
        "notes": collection.notes,
    }
