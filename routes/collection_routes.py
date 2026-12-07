"""REST API endpoints for pickup scheduling, hashed OTP handover, and distribution (/api/collections)."""

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from modules.authentication import csrf, roles_required
from modules.collections import (
    CollectionError,
    confirm_distribution_and_complete,
    get_collection_for_user,
    list_collections_for_user,
    record_collection_failure,
    schedule_pickup_and_generate_otp,
    serialize_collection,
    verify_otp_and_collect,
)

collection_bp = Blueprint("collections", __name__, url_prefix="/api/collections")
csrf.exempt(collection_bp)


def _error_response(err: CollectionError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@collection_bp.get("")
@login_required
def api_list_collections():
    """List collection records scoped by user role and NGO verification."""
    try:
        items = list_collections_for_user(current_user)
    except CollectionError as err:
        return _error_response(err)
    return jsonify({"data": {"count": len(items), "collections": [serialize_collection(c) for c in items]}}), 200


@collection_bp.get("/<int:collection_id>")
@login_required
def api_get_collection(collection_id: int):
    try:
        col = get_collection_for_user(current_user, collection_id)
    except CollectionError as err:
        return _error_response(err)
    return jsonify({"data": {"collection": serialize_collection(col)}}), 200


@collection_bp.post("/<int:collection_id>/schedule")
@roles_required("donor", "ngo", "admin")
def api_schedule_pickup(collection_id: int):
    """Schedule pickup time and generate a one-time hashed handover OTP."""
    payload = request.get_json(silent=True) or {}
    try:
        col, raw_otp = schedule_pickup_and_generate_otp(
            current_user,
            collection_id=collection_id,
            scheduled_pickup_at=payload.get("scheduled_pickup_at"),
            notes=payload.get("notes"),
            generate_otp=bool(payload.get("generate_otp", True)),
        )
    except CollectionError as err:
        return _error_response(err)

    response_data = {"collection": serialize_collection(col)}
    if raw_otp is not None:
        # Plain OTP is returned once to the authorised scheduling party (never stored in DB/logs)
        response_data["handover_otp_once"] = raw_otp
    return jsonify({"message": "Pickup scheduled.", "data": response_data}), 200


@collection_bp.post("/<int:collection_id>/verify-otp")
@roles_required("donor", "ngo", "admin")
def api_verify_otp(collection_id: int):
    """Verify handover OTP and transition collection & donation to Collected."""
    payload = request.get_json(silent=True) or {}
    raw_otp = str(payload.get("otp") or "")
    collected_qty = payload.get("collected_quantity")
    try:
        col = verify_otp_and_collect(
            current_user,
            collection_id=collection_id,
            raw_otp=raw_otp,
            collected_quantity=float(collected_qty) if collected_qty is not None else None,
            notes=payload.get("notes"),
        )
    except CollectionError as err:
        return _error_response(err)

    return jsonify({"message": "Handover OTP verified; marked Collected.", "data": {"collection": serialize_collection(col)}}), 200


@collection_bp.post("/<int:collection_id>/fail")
@roles_required("donor", "ngo", "admin")
def api_fail_collection(collection_id: int):
    """Record a failed collection with mandatory reason."""
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("reason") or "")
    try:
        col = record_collection_failure(current_user, collection_id=collection_id, reason=reason)
    except CollectionError as err:
        return _error_response(err)

    return jsonify({"message": "Collection failure recorded.", "data": {"collection": serialize_collection(col)}}), 200


@collection_bp.post("/<int:collection_id>/distribute")
@roles_required("ngo", "admin")
def api_confirm_distribution(collection_id: int):
    """Confirm distributed quantity and complete donation + ImpactRecord."""
    payload = request.get_json(silent=True) or {}
    if "distributed_quantity" not in payload:
        return jsonify({"error": {"code": "missing_quantity", "message": "distributed_quantity is required."}}), 422
    try:
        col, impact = confirm_distribution_and_complete(
            current_user,
            collection_id=collection_id,
            distributed_quantity=payload["distributed_quantity"],
            notes=payload.get("notes"),
            mark_completed=bool(payload.get("mark_completed", True)),
        )
    except CollectionError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Distribution confirmed.",
                "data": {
                    "collection": serialize_collection(col),
                    "impact_recorded": impact is not None,
                    "estimated_meals": impact.estimated_meals if impact else None,
                },
            }
        ),
        200,
    )
