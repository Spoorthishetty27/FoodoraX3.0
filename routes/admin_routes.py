"""Administrator REST API endpoints for reviewing and verifying NGO applications."""

from flask import Blueprint, jsonify, request, send_file
from flask_login import current_user

from modules.authentication import admin_required, csrf
from modules.ngo_verification import (
    NGOVerificationError,
    admin_decide_ngo,
    get_ngo_application,
    get_ngo_document_path,
    list_ngo_applications,
    serialize_ngo_application,
)

admin_bp = Blueprint("admin_api", __name__, url_prefix="/api/admin")
csrf.exempt(admin_bp)


def _error_response(err: NGOVerificationError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@admin_bp.get("/ngos")
@admin_required
def api_admin_list_ngos():
    """List NGO applications with optional verification status filter."""
    status_filter = request.args.get("status", "").strip() or None
    try:
        ngos = list_ngo_applications(status_filter=status_filter)
    except NGOVerificationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "data": {
                    "count": len(ngos),
                    "ngos": [serialize_ngo_application(org) for org in ngos],
                }
            }
        ),
        200,
    )


@admin_bp.get("/ngos/<int:ngo_id>")
@admin_required
def api_admin_get_ngo(ngo_id: int):
    """Retrieve complete NGO details, submitted documents, and audit trail."""
    try:
        org = get_ngo_application(ngo_id)
    except NGOVerificationError as err:
        return _error_response(err)

    return jsonify({"data": {"ngo": serialize_ngo_application(org, include_audit=True)}}), 200


@admin_bp.get("/ngos/<int:ngo_id>/documents/<int:doc_id>")
@admin_required
def api_admin_download_document(ngo_id: int, doc_id: int):
    """Serve a restricted NGO verification document exclusively to administrators."""
    try:
        doc, path = get_ngo_document_path(ngo_id, doc_id)
    except NGOVerificationError as err:
        return _error_response(err)

    return send_file(
        path,
        mimetype=doc.mime_type,
        as_attachment=False,
        download_name=doc.original_filename,
    )


def _handle_admin_decision(ngo_id: int, decision: str):
    payload = request.get_json(silent=True) or request.form.to_dict(flat=True) or {}
    notes = payload.get("reason") or payload.get("notes")
    try:
        org = admin_decide_ngo(
            admin_user=current_user,
            ngo_org_id=ngo_id,
            decision=decision,
            notes=notes,
        )
    except NGOVerificationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": f"NGO status updated to {org.verification_status}.",
                "data": {"ngo": serialize_ngo_application(org, include_audit=True)},
            }
        ),
        200,
    )


@admin_bp.post("/ngos/<int:ngo_id>/under-review")
@admin_required
def api_admin_under_review(ngo_id: int):
    return _handle_admin_decision(ngo_id, "under_review")


@admin_bp.post("/ngos/<int:ngo_id>/request-documents")
@admin_required
def api_admin_request_documents(ngo_id: int):
    return _handle_admin_decision(ngo_id, "request_documents")


@admin_bp.post("/ngos/<int:ngo_id>/approve")
@admin_required
def api_admin_approve_ngo(ngo_id: int):
    return _handle_admin_decision(ngo_id, "approve")


@admin_bp.post("/ngos/<int:ngo_id>/reject")
@admin_required
def api_admin_reject_ngo(ngo_id: int):
    return _handle_admin_decision(ngo_id, "reject")


@admin_bp.post("/ngos/<int:ngo_id>/suspend")
@admin_required
def api_admin_suspend_ngo(ngo_id: int):
    return _handle_admin_decision(ngo_id, "suspend")
