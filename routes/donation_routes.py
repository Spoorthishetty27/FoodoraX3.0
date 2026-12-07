"""REST API endpoints for FoodoraX food donation management (/api/donations)."""

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from modules.authentication import csrf, roles_required
from modules.donations import (
    DonationError,
    cancel_donation,
    cancel_meal_claim,
    claim_partial_meals,
    create_donation,
    get_donation_for_user,
    get_donor_dashboard_summary,
    list_donations_for_user,
    serialize_donation,
    update_donation,
)

donation_bp = Blueprint("donations", __name__, url_prefix="/api/donations")
claims_bp = Blueprint("claims", __name__, url_prefix="/api/claims")
csrf.exempt(claims_bp)


def _error_response(err: DonationError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@donation_bp.post("")
@roles_required("donor")
def api_create_donation():
    """Create a new surplus food donation for the authenticated donor."""
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": {"code": "invalid_json", "message": "Invalid JSON body."}}), 400

    try:
        donation = create_donation(current_user, payload)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Donation created successfully.",
                "data": {"donation": serialize_donation(donation, viewer_user=current_user)},
            }
        ),
        201,
    )


@donation_bp.get("")
@login_required
def api_list_donations():
    """List donations scoped by the caller's role and verification status."""
    status_filter = request.args.get("status", "").strip() or None
    try:
        donations, viewer_ngo_addr = list_donations_for_user(
            current_user, status_filter=status_filter
        )
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "data": {
                    "count": len(donations),
                    "donations": [
                        serialize_donation(
                            d, viewer_user=current_user, viewer_ngo_address=viewer_ngo_addr
                        )
                        for d in donations
                    ],
                }
            }
        ),
        200,
    )


@donation_bp.get("/summary")
@roles_required("donor")
def api_donor_summary():
    """Return real database counts for the donor dashboard."""
    org = current_user.organisation
    if org is None:
        return jsonify({"error": {"code": "donor_org_required", "message": "Donor organisation missing."}}), 400
    summary = get_donor_dashboard_summary(org.id)
    return (
        jsonify(
            {
                "data": {
                    "total_donations": summary["total_donations"],
                    "available_donations": summary["available_donations"],
                    "accepted_donations": summary["accepted_donations"],
                    "completed_donations": summary["completed_donations"],
                }
            }
        ),
        200,
    )


@donation_bp.get("/<int:donation_id>")
@login_required
def api_get_donation(donation_id: int):
    """Retrieve a single donation with role- and privacy-filtered fields."""
    try:
        donation, viewer_ngo_addr = get_donation_for_user(current_user, donation_id)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "data": {
                    "donation": serialize_donation(
                        donation,
                        viewer_user=current_user,
                        viewer_ngo_address=viewer_ngo_addr,
                    )
                }
            }
        ),
        200,
    )


@donation_bp.put("/<int:donation_id>")
@roles_required("donor", "admin")
def api_update_donation(donation_id: int):
    """Edit an eligible donation owned by the donor (or admin)."""
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": {"code": "invalid_json", "message": "Invalid JSON body."}}), 400

    try:
        donation = update_donation(current_user, donation_id, payload)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Donation updated successfully.",
                "data": {"donation": serialize_donation(donation, viewer_user=current_user)},
            }
        ),
        200,
    )


@donation_bp.post("/<int:donation_id>/cancel")
@roles_required("donor", "admin")
def api_cancel_donation(donation_id: int):
    """Cancel an eligible donation using validated status transitions."""
    try:
        donation = cancel_donation(current_user, donation_id)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Donation cancelled.",
                "data": {"donation": serialize_donation(donation, viewer_user=current_user)},
            }
        ),
        200,
    )


@donation_bp.post("/<int:donation_id>/claim")
@roles_required("ngo")
def api_claim_partial_meals(donation_id: int):
    """Atomically claim a partial or full meal allocation from a surplus donation batch."""
    payload = request.get_json(silent=True) or request.form.to_dict(flat=True) or {}
    meals_requested = payload.get("meals_requested")
    try:
        donation, claim = claim_partial_meals(current_user, donation_id, meals_requested)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": f"Claimed {claim.claimed_meals} meal(s) successfully.",
                "data": {
                    "claim": {
                        "id": claim.id,
                        "donation_id": claim.donation_id,
                        "claimed_meals": claim.claimed_meals,
                        "claim_status": claim.claim_status,
                        "claimed_at": claim.claimed_at.isoformat() if claim.claimed_at else None,
                    },
                    "donation": serialize_donation(donation, viewer_user=current_user),
                },
            }
        ),
        200,
    )


@claims_bp.post("/<int:claim_id>/cancel")
@roles_required("ngo")
def api_cancel_claim(claim_id: int):
    """Cancel a reserved meal claim and release meals back to the donation pool."""
    try:
        donation, claim = cancel_meal_claim(current_user, claim_id)
    except DonationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Meal claim cancelled and released back to pool.",
                "data": {
                    "claim_status": claim.claim_status,
                    "remaining_meals": donation.remaining_meals,
                    "meal_claim_status": donation.meal_claim_status,
                },
            }
        ),
        200,
    )
