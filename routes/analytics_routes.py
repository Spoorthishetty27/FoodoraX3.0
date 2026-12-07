"""REST API endpoints for database-backed Donor, NGO, and Admin impact analytics (/api/analytics)."""

from flask import Blueprint, jsonify, request
from flask_login import current_user

from modules.analytics import (
    get_admin_impact_analytics,
    get_donor_analytics,
    get_ngo_analytics,
)
from modules.authentication import csrf, roles_required
from modules.ngo_verification import NGOVerificationError, require_verified_ngo

analytics_bp = Blueprint("analytics", __name__, url_prefix="/api/analytics")
csrf.exempt(analytics_bp)


@analytics_bp.get("/donor")
@roles_required("donor")
def api_donor_analytics():
    org = current_user.organisation
    if org is None:
        return jsonify({"error": {"code": "org_required", "message": "Organisation missing."}}), 400
    return jsonify({"data": get_donor_analytics(org.id)}), 200


@analytics_bp.get("/ngo")
@roles_required("ngo")
def api_ngo_analytics():
    try:
        org = require_verified_ngo(current_user)
    except NGOVerificationError as err:
        return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code
    return jsonify({"data": get_ngo_analytics(org.id)}), 200


@analytics_bp.get("/admin")
@roles_required("admin")
def api_admin_analytics():
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    try:
        data = get_admin_impact_analytics(start_date=start_date, end_date=end_date)
    except ValueError:
        return jsonify({"error": {"code": "invalid_date", "message": "Invalid start_date or end_date format (use YYYY-MM-DD)."}}), 400
    return jsonify({"data": data}), 200
