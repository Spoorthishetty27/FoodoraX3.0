"""REST authentication endpoints for FoodoraX (/api/auth/*)."""

from flask import Blueprint, current_app, jsonify, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from database.models import Organisation, User
from modules.authentication import (
    AuthError,
    authenticate_user,
    dashboard_endpoint_for_role,
    limiter,
    register_user_and_organisation,
    roles_required,
    serialize_user,
)
from modules.onboarding import (
    OnboardingError,
    admin_login_step1,
    admin_login_step2,
    mark_session_otp_verified,
    send_otp_code,
    send_unified_login_otp,
    verify_otp_code,
    verify_unified_login_otp,
)

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")


def _error_response(err: AuthError):
    return (
        jsonify(
            {
                "error": {
                    "code": err.code,
                    "message": err.message,
                }
            }
        ),
        err.status_code,
    )


@auth_bp.post("/register")
@limiter.limit("10 per minute")
def api_register():
    """Register a new donor or NGO user and organisation."""
    payload = request.get_json(silent=True)
    if payload is None:
        return (
            jsonify(
                {
                    "error": {
                        "code": "invalid_json",
                        "message": "Request body must be valid JSON.",
                    }
                }
            ),
            400,
        )

    try:
        user = register_user_and_organisation(payload)
    except AuthError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": "Registration successful.",
                "data": {"user": serialize_user(user)},
            }
        ),
        201,
    )


@auth_bp.post("/login")
@limiter.limit("15 per minute")
def api_login():
    """Authenticate an existing user and create a secure session."""
    payload = request.get_json(silent=True)
    if payload is None:
        return (
            jsonify(
                {
                    "error": {
                        "code": "invalid_json",
                        "message": "Request body must be valid JSON.",
                    }
                }
            ),
            400,
        )

    try:
        user = authenticate_user(
            email=str(payload.get("email", "")),
            password=str(payload.get("password", "")),
        )
    except AuthError as err:
        return _error_response(err)

    if user.role == "admin" and not current_app.config.get("TESTING"):
        return (
            jsonify(
                {
                    "error": {
                        "code": "admin_2fa_required",
                        "message": "Administrators must sign in using two-step Email + Password + Phone OTP.",
                    }
                }
            ),
            403,
        )

    remember = bool(payload.get("remember", False))
    login_user(user, remember=remember)

    return (
        jsonify(
            {
                "message": "Login successful.",
                "data": {
                    "user": serialize_user(user),
                    "redirect_url": url_for(dashboard_endpoint_for_role(user.role)),
                },
            }
        ),
        200,
    )


@auth_bp.post("/logout")
@login_required
def api_logout():
    """End the authenticated user's session."""
    logout_user()
    session.pop("is_admin", None)
    session.pop("role", None)
    return jsonify({"message": "Logged out successfully.", "data": {"logged_out": True}}), 200


@auth_bp.get("/me")
@login_required
def api_me():
    """Return the currently authenticated user's profile without secrets."""
    return jsonify({"data": {"user": serialize_user(current_user)}}), 200


@auth_bp.get("/admin-overview")
@roles_required("admin")
def api_admin_overview():
    """Admin-only summary endpoint verifying backend role protection."""
    return (
        jsonify(
            {
                "data": {
                    "total_users": User.query.count(),
                    "total_donors": Organisation.query.filter_by(org_type="donor").count(),
                    "total_ngos": Organisation.query.filter_by(org_type="ngo").count(),
                    "pending_ngos": Organisation.query.filter(
                        Organisation.org_type == "ngo",
                        Organisation.verification_status.in_(("PENDING_VERIFICATION", "UNDER_REVIEW")),
                    ).count(),
                }
            }
        ),
        200,
    )


def _onboarding_error(err: OnboardingError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@auth_bp.post("/send-otp")
@limiter.limit("15 per minute")
def api_send_otp():
    """Generate and dispatch a 6-digit registration OTP for email or phone."""
    payload = request.get_json(silent=True) or {}
    identifier = str(payload.get("identifier", ""))
    otp_type = str(payload.get("type") or payload.get("otp_type") or "").strip().lower()
    purpose = str(payload.get("purpose", "registration")).strip().lower() or "registration"
    try:
        code, delivery_mode = send_otp_code(
            identifier=identifier,
            otp_type=otp_type,
            purpose=purpose,
            return_metadata=True,
        )
    except OnboardingError as err:
        return _onboarding_error(err)
    resp = {
        "success": True,
        "message": "OTP sent successfully",
        "delivery_mode": delivery_mode,
    }
    if delivery_mode == "demo" and not current_app.config.get("DISABLE_DEMO_OTP", False):
        resp["demo_otp"] = code
    return jsonify(resp), 200


@auth_bp.post("/verify-otp")
@limiter.limit("20 per minute")
def api_verify_otp():
    """Validate a 6-digit registration OTP and record verification in session."""
    payload = request.get_json(silent=True) or {}
    identifier = str(payload.get("identifier", ""))
    otp_type = str(payload.get("type") or payload.get("otp_type") or "").strip().lower()
    raw_otp = str(payload.get("otp", ""))
    purpose = str(payload.get("purpose", "registration")).strip().lower() or "registration"
    try:
        norm_id = verify_otp_code(
            identifier=identifier, otp_type=otp_type, raw_code=raw_otp, purpose=purpose
        )
        mark_session_otp_verified(otp_type, norm_id)
    except OnboardingError as err:
        return _onboarding_error(err)
    return jsonify({"success": True, "message": f"{otp_type.title()} verified successfully."}), 200


@auth_bp.post("/login-otp/send")
@limiter.limit("15 per minute")
def api_login_otp_send():
    """Send unified OTP login code for registered NGO or Food Donor."""
    payload = request.get_json(silent=True) or {}
    role = str(payload.get("role", "")).strip().lower()
    channel = str(payload.get("channel", "")).strip().lower()
    identifier = str(payload.get("identifier", ""))
    try:
        result = send_unified_login_otp(role=role, channel=channel, identifier=identifier)
    except OnboardingError as err:
        return _onboarding_error(err)
    return jsonify(result), 200


@auth_bp.post("/login-otp/verify")
@limiter.limit("20 per minute")
def api_login_otp_verify():
    """Verify login OTP for NGO or Food Donor and start authenticated session."""
    payload = request.get_json(silent=True) or {}
    role = str(payload.get("role", "")).strip().lower()
    channel = str(payload.get("channel", "")).strip().lower()
    identifier = str(payload.get("identifier", ""))
    otp = str(payload.get("otp", ""))
    try:
        result = verify_unified_login_otp(
            role=role, channel=channel, identifier=identifier, otp=otp
        )
    except OnboardingError as err:
        return _onboarding_error(err)
    return jsonify(result), 200


@auth_bp.post("/admin/login-step1")
@limiter.limit("10 per minute")
def api_admin_login_step1():
    """Step 1 of Admin 2FA: check email/password and send OTP to admin's phone."""
    payload = request.get_json(silent=True) or {}
    try:
        result = admin_login_step1(
            email=str(payload.get("email", "")),
            password=str(payload.get("password", "")),
        )
    except OnboardingError as err:
        return _onboarding_error(err)
    return jsonify(result), 200


@auth_bp.post("/admin/login-step2")
@limiter.limit("15 per minute")
def api_admin_login_step2():
    """Step 2 of Admin 2FA: verify phone OTP and unlock /admin/verifications."""
    payload = request.get_json(silent=True) or {}
    try:
        result = admin_login_step2(otp=str(payload.get("otp", "")))
    except OnboardingError as err:
        return _onboarding_error(err)
    return jsonify(result), 200
