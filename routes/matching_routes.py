"""REST API endpoints for FoodoraX intelligent NGO matching (/api/matching)."""

from flask import Blueprint, jsonify, request
from flask_login import current_user

from modules.authentication import csrf, roles_required
from modules.matching import (
    MatchingError,
    accept_match,
    find_matches_for_donation,
    get_recommendations_for_donation,
    list_ngo_opportunities,
    reject_match,
    serialize_match,
)

matching_bp = Blueprint("matching", __name__, url_prefix="/api/matching")
csrf.exempt(matching_bp)


def _error_response(err: MatchingError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@matching_bp.post("/donations/<int:donation_id>/find")
@roles_required("donor", "admin")
def api_find_matches(donation_id: int):
    """Evaluate and rank verified NGOs for a donation."""
    payload = request.get_json(silent=True) or {}
    limit = payload.get("limit", 5)
    radius_km = payload.get("radius_km")
    try:
        result = find_matches_for_donation(
            donation_id,
            actor_user=current_user,
            limit=int(limit),
            radius_km=float(radius_km) if radius_km is not None else None,
        )
    except MatchingError as err:
        return _error_response(err)

    return jsonify({"message": "Matching completed.", "data": result}), 200


@matching_bp.get("/donations/<int:donation_id>/recommendations")
@roles_required("donor", "admin")
def api_get_recommendations(donation_id: int):
    """Fetch ranked NGO recommendations and explanations for a donation."""
    try:
        recs = get_recommendations_for_donation(current_user, donation_id)
    except MatchingError as err:
        return _error_response(err)

    return jsonify({"data": {"count": len(recs), "recommendations": recs}}), 200


@matching_bp.get("/ngo/opportunities")
@roles_required("ngo")
def api_ngo_opportunities():
    """Return eligible match opportunities for the logged-in verified NGO."""
    try:
        opportunities = list_ngo_opportunities(current_user)
    except MatchingError as err:
        return _error_response(err)

    return jsonify({"data": {"count": len(opportunities), "opportunities": opportunities}}), 200


@matching_bp.post("/<int:match_id>/accept")
@roles_required("ngo")
def api_accept_match(match_id: int):
    """Atomically accept a donation match as a verified NGO."""
    try:
        match, collection = accept_match(current_user, match_id)
    except MatchingError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Donation accepted successfully.",
                "data": {
                    "match": serialize_match(match, include_donation_for_user=current_user),
                    "collection_id": collection.id,
                },
            }
        ),
        200,
    )


@matching_bp.post("/<int:match_id>/reject")
@roles_required("ngo")
def api_reject_match(match_id: int):
    """Reject a recommendation with optional reason and trigger alternative matching."""
    payload = request.get_json(silent=True) or {}
    reason = payload.get("reason")
    try:
        result = reject_match(current_user, match_id, reason=reason)
    except MatchingError as err:
        return _error_response(err)

    return jsonify({"message": "Match recommendation declined.", "data": result}), 200
