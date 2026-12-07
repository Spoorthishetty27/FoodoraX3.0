"""Transparent rule-based intelligent NGO matching engine for FoodoraX.

Evaluates verified, active, available NGOs using configurable weighted scoring
(not a trained ML model), enforces atomic acceptance to prevent double-booking,
and automatically searches for alternative NGOs upon rejection.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from flask import current_app

from database import db
from database.models import Collection, Donation, Match, Notification, Organisation, utc_now
from modules.address_service import get_primary_address, haversine_distance_km
from modules.donations import expire_stale_donations, serialize_donation
from modules.ngo_verification import NGOVerificationError, require_verified_ngo

# Conservative pickup travel speed & prep buffer for deadline compatibility checks
ASSUMED_CITY_SPEED_KMH = 20.0
PICKUP_BUFFER_MINUTES = 20.0


class MatchingError(Exception):
    """Domain error for matching eligibility, permissions, or concurrency conflicts."""

    def __init__(self, message: str, status_code: int = 400, code: str = "matching_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_matching_weights() -> dict[str, float]:
    """Load configurable matching weights from Flask config and normalize to sum 1.0."""
    raw = {
        "distance": float(current_app.config.get("MATCH_WEIGHT_DISTANCE", 0.30)),
        "category": float(current_app.config.get("MATCH_WEIGHT_CATEGORY", 0.25)),
        "capacity": float(current_app.config.get("MATCH_WEIGHT_CAPACITY", 0.20)),
        "deadline": float(current_app.config.get("MATCH_WEIGHT_DEADLINE", 0.15)),
        "availability": float(current_app.config.get("MATCH_WEIGHT_AVAILABILITY", 0.10)),
    }
    total = sum(max(0.0, v) for v in raw.values())
    if total <= 0:
        return {"distance": 0.30, "category": 0.25, "capacity": 0.20, "deadline": 0.15, "availability": 0.10}
    return {k: round(max(0.0, v) / total, 4) for k, v in raw.items()}


def _estimate_required_portions(donation: Donation) -> float:
    """Estimate portion capacity demand from donation quantity and unit."""
    qty = float(donation.quantity or 0)
    unit = (donation.quantity_unit or "portions").lower()
    if unit == "kg":
        return qty * 3.0
    if unit == "trays":
        return qty * 10.0
    if unit == "boxes":
        return qty * 5.0
    if unit == "litres":
        return qty * 3.0
    return qty


def _active_accepted_portions(ngo_org_id: int) -> float:
    """Compute portion load currently assigned to an NGO's active Accepted donations."""
    active_donations = (
        db.session.query(Donation)
        .join(Match, Match.donation_id == Donation.id)
        .filter(
            Match.ngo_org_id == ngo_org_id,
            Match.status == "Accepted",
            Donation.status == "Accepted",
        )
        .all()
    )
    return sum(_estimate_required_portions(d) for d in active_donations)


def _evaluate_ngo_for_donation(
    *,
    ngo: Organisation,
    donation: Donation,
    pickup_lat: float,
    pickup_lon: float,
    rejected_ngo_ids: set[int],
    max_radius_km: float,
    weights: dict[str, float],
    now: datetime,
) -> tuple[bool, dict[str, Any]]:
    """Evaluate eligibility and compute normalized weighted score + transparent explanation."""
    if ngo.org_type != "ngo":
        return False, {"ngo_id": ngo.id, "ngo_name": ngo.name, "reason": "Organisation is not an NGO."}
    if ngo.verification_status != "VERIFIED":
        return False, {
            "ngo_id": ngo.id,
            "ngo_name": ngo.name,
            "reason": f"NGO verification status is '{ngo.verification_status}', not VERIFIED.",
        }
    if not ngo.is_active:
        return False, {"ngo_id": ngo.id, "ngo_name": ngo.name, "reason": "NGO account is inactive/suspended."}
    if not ngo.is_available:
        return False, {"ngo_id": ngo.id, "ngo_name": ngo.name, "reason": "NGO availability is currently paused."}
    if ngo.id in rejected_ngo_ids:
        return False, {"ngo_id": ngo.id, "ngo_name": ngo.name, "reason": "NGO already rejected this donation."}

    ngo_addr = get_primary_address(ngo.id)
    if (
        ngo_addr is None
        or ngo_addr.geocoding_status != "resolved"
        or ngo_addr.latitude is None
        or ngo_addr.longitude is None
    ):
        return False, {"ngo_id": ngo.id, "ngo_name": ngo.name, "reason": "NGO address is missing resolved coordinates."}

    dist_km = haversine_distance_km(pickup_lat, pickup_lon, ngo_addr.latitude, ngo_addr.longitude)
    if dist_km is None or dist_km > max_radius_km:
        return False, {
            "ngo_id": ngo.id,
            "ngo_name": ngo.name,
            "reason": f"Distance ({dist_km} km) exceeds {max_radius_km} km search radius.",
        }

    accepted_cats = [str(c).strip() for c in (ngo.accepted_food_categories or []) if str(c).strip()]
    if accepted_cats and donation.food_category not in accepted_cats:
        return False, {
            "ngo_id": ngo.id,
            "ngo_name": ngo.name,
            "reason": f"NGO does not accept category '{donation.food_category}'.",
        }

    required_portions = _estimate_required_portions(donation)
    active_load = _active_accepted_portions(ngo.id)
    if ngo.max_capacity_portions is not None:
        available_capacity = float(ngo.max_capacity_portions) - active_load
        if available_capacity < required_portions:
            return False, {
                "ngo_id": ngo.id,
                "ngo_name": ngo.name,
                "reason": (
                    f"Insufficient available capacity ({max(0.0, available_capacity):.1f} portions free, "
                    f"{required_portions:.1f} required)."
                ),
            }
    else:
        available_capacity = None

    remaining_minutes = (_to_utc(donation.pickup_deadline) - now).total_seconds() / 60.0
    needed_minutes = (dist_km / ASSUMED_CITY_SPEED_KMH) * 60.0 + PICKUP_BUFFER_MINUTES
    if remaining_minutes < needed_minutes:
        return False, {
            "ngo_id": ngo.id,
            "ngo_name": ngo.name,
            "reason": (
                f"Only {remaining_minutes:.0f} min remaining before deadline; "
                f"estimated {needed_minutes:.0f} min needed for travel and handover."
            ),
        }

    # --- Normalized Sub-scores (0.0 to 1.0) ---
    s_dist = max(0.0, 1.0 - (dist_km / max_radius_km)) if max_radius_km > 0 else 1.0
    s_cat = 1.0 if (accepted_cats and donation.food_category in accepted_cats) else 0.70
    if available_capacity is None:
        s_cap = 0.60
    else:
        headroom = (available_capacity - required_portions) / max(required_portions, 1.0)
        s_cap = min(1.0, 0.60 + 0.40 * min(headroom, 1.0))
    s_time = min(1.0, remaining_minutes / max(needed_minutes * 2.0, 60.0))
    s_avail = 1.0 if active_load == 0 else 0.80

    weighted_0_to_1 = (
        weights["distance"] * s_dist
        + weights["category"] * s_cat
        + weights["capacity"] * s_cap
        + weights["deadline"] * s_time
        + weights["availability"] * s_avail
    )
    total_score = round(min(100.0, max(0.0, weighted_0_to_1 * 100.0)), 2)

    summary_parts = [
        "verified NGO",
        f"~{dist_km} km away",
        "compatible food category" if s_cat == 1.0 else "accepts general categories",
        "sufficient collection capacity",
        "available before pickup deadline",
    ]
    explanation = {
        "methodology": "Deterministic configurable weighted scoring (rule-based, not ML).",
        "weights": weights,
        "sub_scores": {
            "distance": round(s_dist, 3),
            "category": round(s_cat, 3),
            "capacity": round(s_cap, 3),
            "deadline": round(s_time, 3),
            "availability": round(s_avail, 3),
        },
        "distance_km": dist_km,
        "required_portions_estimate": round(required_portions, 1),
        "available_capacity_portions": round(available_capacity, 1) if available_capacity is not None else None,
        "remaining_minutes": round(remaining_minutes, 1),
        "needed_minutes_estimate": round(needed_minutes, 1),
        "summary": f"Recommended because this NGO is {', '.join(summary_parts)}.",
    }
    return True, {"ngo": ngo, "score": total_score, "distance_km": dist_km, "explanation": explanation}


def find_matches_for_donation(
    donation_id: int,
    *,
    actor_user=None,
    limit: int = 5,
    radius_km: float | None = None,
) -> dict[str, Any]:
    """Evaluate all NGOs for a donation, persist ranked Match recommendations, and return summary."""
    donation = db.session.get(Donation, donation_id)
    if donation is None:
        raise MatchingError("Donation not found.", 404, "not_found")

    if actor_user is not None and actor_user.role != "admin":
        org = getattr(actor_user, "organisation", None)
        if actor_user.role != "donor" or org is None or donation.donor_org_id != org.id:
            raise MatchingError("You are not authorised to run matching for this donation.", 403, "forbidden")

    expire_stale_donations([donation])
    if donation.status not in {"Available", "Matched"}:
        raise MatchingError(
            f"Cannot match a donation in '{donation.status}' state.",
            status_code=409,
            code="donation_not_matchable",
        )

    pickup_addr = donation.pickup_address
    if (
        pickup_addr is None
        or pickup_addr.geocoding_status != "resolved"
        or pickup_addr.latitude is None
        or pickup_addr.longitude is None
    ):
        raise MatchingError(
            "Donation pickup address must be geocoded before finding NGO matches.",
            status_code=422,
            code="pickup_not_geocoded",
        )

    now = utc_now()
    weights = get_matching_weights()
    max_radius = float(radius_km or current_app.config.get("MATCH_MAX_RADIUS_KM", 15.0))

    existing_matches = Match.query.filter_by(donation_id=donation.id).all()
    rejected_ngo_ids = {m.ngo_org_id for m in existing_matches if m.status == "Rejected"}
    existing_by_ngo = {m.ngo_org_id: m for m in existing_matches}

    all_ngos = Organisation.query.filter_by(org_type="ngo").all()
    candidates: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for ngo in all_ngos:
        ok, payload = _evaluate_ngo_for_donation(
            ngo=ngo,
            donation=donation,
            pickup_lat=pickup_addr.latitude,
            pickup_lon=pickup_addr.longitude,
            rejected_ngo_ids=rejected_ngo_ids,
            max_radius_km=max_radius,
            weights=weights,
            now=now,
        )
        if ok:
            candidates.append(payload)
        else:
            excluded.append(payload)

    candidates.sort(key=lambda item: (-item["score"], item["distance_km"], item["ngo"].id))
    top_candidates = candidates[: max(1, min(limit, 20))]
    chosen_ids = {item["ngo"].id for item in top_candidates}

    # Supersede old Recommended matches that fell out of the new top set
    for m in existing_matches:
        if m.status == "Recommended" and m.ngo_org_id not in chosen_ids:
            m.status = "Superseded"

    persisted_matches: list[Match] = []
    for idx, item in enumerate(top_candidates, start=1):
        ngo = item["ngo"]
        match_row = existing_by_ngo.get(ngo.id)
        if match_row is None:
            match_row = Match(
                donation_id=donation.id,
                ngo_org_id=ngo.id,
                score=item["score"],
                distance_km=item["distance_km"],
                explanation_json=item["explanation"],
                rank_order=idx,
                status="Recommended",
            )
            db.session.add(match_row)
            db.session.add(
                Notification(
                    user_id=ngo.user_id,
                    title="New Surplus Food Match",
                    message=(
                        f"{donation.food_name} ({donation.quantity} {donation.quantity_unit}) "
                        f"is available ~{item['distance_km']} km from your NGO."
                    ),
                    category="match",
                    related_entity_type="donation",
                    related_entity_id=donation.id,
                )
            )
        else:
            match_row.score = item["score"]
            match_row.distance_km = item["distance_km"]
            match_row.explanation_json = item["explanation"]
            match_row.rank_order = idx
            if match_row.status == "Superseded":
                match_row.status = "Recommended"
        persisted_matches.append(match_row)

    if persisted_matches and donation.status == "Available":
        donation.transition_to("Matched")
    elif not persisted_matches and donation.status == "Matched":
        donation.transition_to("Available")

    db.session.commit()
    return {
        "donation_id": donation.id,
        "donation_status": donation.status,
        "recommendations": [serialize_match(m) for m in persisted_matches],
        "excluded_ngos": excluded,
    }


def serialize_match(match: Match, *, include_donation_for_user=None) -> dict[str, Any]:
    """Serialize a Match recommendation cleanly with score breakdown and NGO summary."""
    ngo = match.ngo_organisation
    ngo_addr = get_primary_address(ngo.id) if ngo else None
    payload = {
        "id": match.id,
        "donation_id": match.donation_id,
        "ngo_org_id": match.ngo_org_id,
        "ngo_name": ngo.name if ngo else None,
        "ngo_verification_status": ngo.verification_status if ngo else None,
        "ngo_area": f"{ngo_addr.area_locality}, {ngo_addr.city}" if ngo_addr else None,
        "ngo_capacity_portions": ngo.max_capacity_portions if ngo else None,
        "score": match.score,
        "distance_km": match.distance_km,
        "rank_order": match.rank_order,
        "status": match.status,
        "rejection_reason": match.rejection_reason,
        "explanation": match.explanation_json or {},
        "responded_at": match.responded_at.isoformat() if match.responded_at else None,
        "created_at": match.created_at.isoformat() if match.created_at else None,
    }
    if include_donation_for_user is not None and match.donation is not None:
        payload["donation"] = serialize_donation(
            match.donation,
            viewer_user=include_donation_for_user,
            viewer_ngo_address=ngo_addr,
        )
    return payload


def get_recommendations_for_donation(user, donation_id: int) -> list[dict[str, Any]]:
    """Return persisted Match recommendations for an authorised donor or admin."""
    donation = db.session.get(Donation, donation_id)
    if donation is None:
        raise MatchingError("Donation not found.", 404, "not_found")
    if user.role != "admin":
        org = getattr(user, "organisation", None)
        if user.role != "donor" or org is None or donation.donor_org_id != org.id:
            raise MatchingError("You are not authorised to view matches for this donation.", 403, "forbidden")

    expire_stale_donations([donation])
    matches = (
        Match.query.filter_by(donation_id=donation.id)
        .order_by(Match.rank_order.asc(), Match.score.desc())
        .all()
    )
    return [serialize_match(m) for m in matches]


def list_ngo_opportunities(ngo_user) -> list[dict[str, Any]]:
    """Return active Recommended and Accepted matches for a verified NGO."""
    try:
        ngo_org = require_verified_ngo(ngo_user)
    except NGOVerificationError as err:
        raise MatchingError(err.message, err.status_code, err.code) from err

    expire_stale_donations()
    matches = (
        Match.query.join(Donation, Match.donation_id == Donation.id)
        .filter(
            Match.ngo_org_id == ngo_org.id,
            Match.status.in_(("Recommended", "Accepted")),
            Donation.status.in_(("Matched", "Accepted", "Collected", "Distributed", "Completed")),
        )
        .order_by(Donation.pickup_deadline.asc(), Match.score.desc())
        .all()
    )
    return [serialize_match(m, include_donation_for_user=ngo_user) for m in matches]


def accept_match(ngo_user, match_id: int) -> tuple[Match, Collection]:
    """Atomically accept a matched donation, preventing two NGOs from claiming it."""
    try:
        ngo_org = require_verified_ngo(ngo_user)
    except NGOVerificationError as err:
        raise MatchingError(err.message, err.status_code, err.code) from err

    match = db.session.get(Match, match_id)
    if match is None:
        raise MatchingError("Match recommendation not found.", 404, "not_found")
    if match.ngo_org_id != ngo_org.id:
        raise MatchingError("You can only accept matches assigned to your NGO.", 403, "forbidden")
    if match.status != "Recommended":
        raise MatchingError(
            f"This match is '{match.status}' and cannot be accepted.",
            status_code=409,
            code="match_not_acceptable",
        )

    donation = db.session.get(Donation, match.donation_id)
    if donation is None:
        raise MatchingError("Related donation not found.", 404, "not_found")

    now = utc_now()
    if _to_utc(donation.pickup_deadline) <= now:
        expire_stale_donations([donation])
        raise MatchingError("This donation has expired and can no longer be accepted.", 409, "donation_expired")

    # Atomic conditional update prevents concurrent double-acceptance by two NGOs
    updated_rows = (
        Donation.query.filter(
            Donation.id == donation.id,
            Donation.status.in_(("Available", "Matched")),
        ).update({"status": "Accepted", "updated_at": now}, synchronize_session=False)
    )
    if updated_rows != 1:
        db.session.rollback()
        raise MatchingError(
            "This donation has already been accepted or closed.",
            status_code=409,
            code="already_claimed",
        )

    match.status = "Accepted"
    match.responded_at = now

    # Supersede competing recommendations for the same donation
    other_matches = Match.query.filter(
        Match.donation_id == donation.id,
        Match.id != match.id,
        Match.status == "Recommended",
    ).all()
    for other in other_matches:
        other.status = "Superseded"

    # Ensure a Collection record exists for pickup scheduling & OTP handover
    collection = Collection.query.filter_by(donation_id=donation.id).first()
    if collection is None:
        collection = Collection(
            donation_id=donation.id,
            match_id=match.id,
            ngo_org_id=ngo_org.id,
            status="Scheduled",
        )
        db.session.add(collection)

    donor_org = donation.donor_organisation
    if donor_org is not None:
        db.session.add(
            Notification(
                user_id=donor_org.user_id,
                title="Donation Accepted by Verified NGO",
                message=(
                    f"{ngo_org.name} accepted '{donation.food_name}' "
                    f"({donation.quantity} {donation.quantity_unit})."
                ),
                category="match",
                related_entity_type="donation",
                related_entity_id=donation.id,
            )
        )

    db.session.commit()
    return match, collection


def reject_match(ngo_user, match_id: int, reason: str | None = None) -> dict[str, Any]:
    """Reject a recommendation, notify donor, and automatically seek alternative verified NGOs."""
    try:
        ngo_org = require_verified_ngo(ngo_user)
    except NGOVerificationError as err:
        raise MatchingError(err.message, err.status_code, err.code) from err

    match = db.session.get(Match, match_id)
    if match is None:
        raise MatchingError("Match recommendation not found.", 404, "not_found")
    if match.ngo_org_id != ngo_org.id:
        raise MatchingError("You can only reject matches assigned to your NGO.", 403, "forbidden")
    if match.status != "Recommended":
        raise MatchingError(
            f"Only 'Recommended' matches can be rejected (current: '{match.status}').",
            status_code=409,
            code="match_not_rejectable",
        )

    match.status = "Rejected"
    match.rejection_reason = (reason or "").strip() or None
    match.responded_at = utc_now()

    donation = db.session.get(Donation, match.donation_id)
    if donation is not None and donation.donor_organisation is not None:
        reason_text = f" Reason: {match.rejection_reason}." if match.rejection_reason else ""
        db.session.add(
            Notification(
                user_id=donation.donor_organisation.user_id,
                title="NGO Declined Match Recommendation",
                message=f"{ngo_org.name} declined '{donation.food_name}'.{reason_text}",
                category="match",
                related_entity_type="donation",
                related_entity_id=donation.id,
            )
        )

    db.session.commit()

    # Run alternative matching if donation is still open and not expired/cancelled
    alternative_result = None
    if donation is not None:
        expire_stale_donations([donation])
        if donation.status in {"Available", "Matched"}:
            alternative_result = find_matches_for_donation(donation.id)

    return {
        "rejected_match": serialize_match(match),
        "alternative_matching": alternative_result,
    }
