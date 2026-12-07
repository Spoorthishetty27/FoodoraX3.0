"""REST API endpoints for NGO registration, login status enforcement, profile, and resubmission."""

from flask import Blueprint, jsonify, request, url_for
from flask_login import current_user, login_required, login_user

from database.models import NGOProfile
from modules.authentication import AuthError, csrf, limiter, roles_required
from modules.ngo_verification import (
    NGOVerificationError,
    authenticate_ngo_for_api,
    register_ngo_application,
    require_verified_ngo,
    serialize_ngo_application,
    submit_corrected_documents,
)
from modules.onboarding import get_ngo_sla_status

ngo_bp = Blueprint("ngo", __name__, url_prefix="/api/ngo")
csrf.exempt(ngo_bp)


def _error_response(message: str, status_code: int, code: str):
    return jsonify({"error": {"code": code, "message": message}}), status_code


def _extract_ngo_payload_and_files():
    if request.is_json:
        payload = request.get_json(silent=True)
        if payload is None:
            return None, []
        return payload, []
    payload = request.form.to_dict(flat=True)
    if "document_types" in request.form:
        payload["document_types"] = request.form.getlist("document_types")
    files = request.files.getlist("documents") or request.files.getlist("document")
    if not files and "supporting_document" in request.files:
        files = [request.files["supporting_document"]]
    return payload, files


@ngo_bp.post("/register")
@limiter.limit("10 per minute")
def api_ngo_register():
    """Register a new NGO with organisation details, address, and verification documents."""
    payload, files = _extract_ngo_payload_and_files()
    if payload is None:
        return _error_response("Request body must be multipart form data or valid JSON.", 400, "invalid_payload")

    try:
        user, org = register_ngo_application(payload, files=files)
    except NGOVerificationError as err:
        return _error_response(err.message, err.status_code, err.code)

    return (
        jsonify(
            {
                "message": (
                    "Thank you for submitting your NGO registration and verification certificate(s). "
                    "Your certificates will be manually verified by our team, and your NGO will be "
                    "officially registered under FoodoraX after verification is completed."
                ),
                "data": {
                    "ngo": serialize_ngo_application(org),
                    "user_id": user.id,
                },
            }
        ),
        201,
    )


@ngo_bp.post("/login")
@limiter.limit("15 per minute")
def api_ngo_login():
    """Authenticate an NGO and enforce backend verification status before granting access."""
    payload = request.get_json(silent=True) or request.form.to_dict(flat=True)
    if not payload:
        return _error_response("Email and password are required.", 400, "missing_credentials")

    try:
        user, org = authenticate_ngo_for_api(
            email=str(payload.get("email", "")),
            password=str(payload.get("password", "")),
        )
    except AuthError as err:
        return _error_response(err.message, err.status_code, err.code)
    except NGOVerificationError as err:
        return _error_response(err.message, err.status_code, err.code)

    login_user(user, remember=bool(payload.get("remember", False)))
    return (
        jsonify(
            {
                "message": "NGO login successful.",
                "data": {
                    "ngo": serialize_ngo_application(org),
                    "redirect_url": url_for("pages.ngo_dashboard"),
                },
            }
        ),
        200,
    )


@ngo_bp.get("/profile")
@roles_required("ngo")
def api_ngo_profile():
    """Return the verified NGO's profile; blocks unverified/suspended NGOs on backend."""
    try:
        org = require_verified_ngo(current_user)
    except NGOVerificationError as err:
        return _error_response(err.message, err.status_code, err.code)

    return jsonify({"data": {"ngo": serialize_ngo_application(org, include_audit=True)}}), 200


@ngo_bp.put("/profile")
@ngo_bp.patch("/profile")
@roles_required("ngo")
def api_ngo_update_profile():
    """Allow verified NGO to toggle availability or update description, never verification_status."""
    payload = request.get_json(silent=True)
    if payload is None:
        return _error_response("Request body must be valid JSON.", 400, "invalid_json")

    if "verification_status" in payload:
        return _error_response(
            "NGOs cannot modify their own verification status.",
            403,
            "verification_status_forbidden",
        )

    try:
        org = require_verified_ngo(current_user)
    except NGOVerificationError as err:
        return _error_response(err.message, err.status_code, err.code)

    from database import db

    if "is_available" in payload:
        org.is_available = bool(payload["is_available"])
    if "description" in payload:
        org.description = str(payload["description"] or "").strip() or org.description
    if "max_capacity_portions" in payload and payload["max_capacity_portions"] is not None:
        try:
            org.max_capacity_portions = int(payload["max_capacity_portions"])
        except (TypeError, ValueError) as exc:
            return _error_response(str(exc), 422, "validation_error")

    db.session.commit()
    return jsonify({"message": "NGO profile updated.", "data": {"ngo": serialize_ngo_application(org)}}), 200


@ngo_bp.post("/documents")
@roles_required("ngo")
def api_ngo_resubmit_documents():
    """Allow a non-suspended NGO to upload corrected or additional verification documents."""
    files = request.files.getlist("documents") or request.files.getlist("document")
    notes = request.form.get("notes")
    doc_type = request.form.get("document_type", "other")
    try:
        docs = submit_corrected_documents(
            current_user, files=files, notes=notes, document_type=doc_type
        )
    except NGOVerificationError as err:
        return _error_response(err.message, err.status_code, err.code)

    return (
        jsonify(
            {
                "message": "Verification document(s) uploaded for administrator review.",
                "data": {"uploaded_count": len(docs)},
            }
        ),
        201,
    )


@ngo_bp.post("/verify-status")
@roles_required("ngo")
def api_ngo_verify_status():
    """Return Express 2-hour SLA remaining seconds, current stage, and status."""
    org = current_user.organisation
    profile = NGOProfile.query.filter_by(user_id=current_user.id).first()
    sla = get_ngo_sla_status(org, profile)
    return jsonify({"data": sla}), 200
