"""Authentication, registration, session security, and RBAC for FoodoraX."""

from __future__ import annotations

from functools import wraps
from urllib.parse import urlparse

from flask import Flask, current_app, jsonify, redirect, render_template, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, current_user, logout_user
from flask_wtf.csrf import CSRFProtect

from database import db
from database.models import (
    Address,
    FOOD_CATEGORIES,
    Organisation,
    STRICT_PASSWORD_ERROR_MSG,
    SUPPORTED_LANGUAGES,
    User,
    validate_strict_password,
)

login_manager = LoginManager()
login_manager.session_protection = "strong"
csrf = CSRFProtect()
limiter = Limiter(key_func=get_remote_address)

PUBLIC_REGISTER_ROLES = ("donor", "ngo")

ROLE_DASHBOARD_ENDPOINTS = {
    "donor": "pages.donor_dashboard",
    "ngo": "pages.ngo_dashboard",
    "admin": "pages.admin_dashboard",
}

REQUIRED_POSTAL_FIELDS = (
    "building_or_org_name",
    "street_address",
    "area_locality",
    "city",
    "state",
    "pin_code",
)


class AuthError(Exception):
    """Domain error raised for authentication, registration, or RBAC failures."""

    def __init__(self, message: str, status_code: int = 400, code: str = "auth_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _is_api_request() -> bool:
    return request.path.startswith("/api/")


def dashboard_endpoint_for_role(role: str) -> str:
    """Return the Flask endpoint name for a user's role dashboard."""
    return ROLE_DASHBOARD_ENDPOINTS.get(role, "pages.index")


def is_safe_redirect_url(target: str | None) -> bool:
    """Allow only local relative redirects to prevent open-redirect attacks."""
    if not target:
        return False
    parsed = urlparse(target)
    return parsed.scheme == "" and parsed.netloc == "" and target.startswith("/")


def init_auth(app: Flask) -> None:
    """Initialize CSRF protection, rate limiting, and Flask-Login."""
    csrf.init_app(app)
    limiter.init_app(app)
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(user_id: str) -> User | None:
        if not user_id or not user_id.isdigit():
            return None
        user = db.session.get(User, int(user_id))
        if user is None or not user.is_active:
            return None
        return user

    @login_manager.unauthorized_handler
    def handle_unauthorized():
        if _is_api_request():
            return (
                jsonify(
                    {
                        "error": {
                            "code": "unauthorized",
                            "message": "Authentication is required.",
                        }
                    }
                ),
                401,
            )
        return redirect(url_for("pages.login_page", next=request.path))


def roles_required(*allowed_roles: str):
    """Enforce backend authentication and role-based access control."""

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return login_manager.unauthorized()

            if not current_user.is_active:
                logout_user()
                if _is_api_request():
                    return (
                        jsonify(
                            {
                                "error": {
                                    "code": "account_inactive",
                                    "message": "This account has been deactivated.",
                                }
                            }
                        ),
                        403,
                    )
                return redirect(url_for("pages.login_page"))

            if current_user.role not in allowed_roles:
                if _is_api_request():
                    return (
                        jsonify(
                            {
                                "error": {
                                    "code": "forbidden",
                                    "message": "You do not have permission to access this resource.",
                                }
                            }
                        ),
                        403,
                    )
                return (
                    render_template(
                        "error.html",
                        status_code=403,
                        title="Access Restricted",
                        message="Your account role does not have permission to open this page.",
                    ),
                    403,
                )

            return view_func(*args, **kwargs)

        return wrapped

    return decorator


def admin_required(view_func):
    """Require an authenticated admin (via static session['is_admin'] or admin user role)."""

    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if session.get("is_admin") is True:
            return view_func(*args, **kwargs)

        if not current_user.is_authenticated:
            if _is_api_request():
                return (
                    jsonify(
                        {
                            "error": {
                                "code": "unauthorized",
                                "message": "Administrator authentication is required.",
                            }
                        }
                    ),
                    401,
                )
            return redirect(url_for("pages.admin_login_page", next=request.path))

        if not current_user.is_active or current_user.role != "admin":
            if _is_api_request():
                return (
                    jsonify(
                        {
                            "error": {
                                "code": "forbidden",
                                "message": "Administrator access is required.",
                            }
                        }
                    ),
                    403,
                )
            return (
                render_template(
                    "error.html",
                    status_code=403,
                    title="Access Restricted",
                    message="Only verified administrators may access this page.",
                ),
                403,
            )

        return view_func(*args, **kwargs)

    return wrapped


def serialize_user(user: User) -> dict:
    """Return a safe public representation of a User without password hashes."""
    org = user.organisation
    org_data = None
    if org is not None:
        org_data = {
            "id": org.id,
            "org_type": org.org_type,
            "ngo_type": org.ngo_type,
            "name": org.name,
            "donor_category": org.donor_category,
            "registration_number": org.registration_number,
            "website": org.website,
            "description": org.description,
            "contact_name": org.contact_name,
            "contact_email": org.contact_email,
            "contact_phone": org.contact_phone,
            "max_capacity_portions": org.max_capacity_portions,
            "accepted_food_categories": org.accepted_food_categories or [],
            "verification_status": org.verification_status,
            "verification_notes": org.verification_notes,
            "is_available": org.is_available,
            "is_eligible_for_matching": org.is_eligible_for_matching,
        }

    return {
        "id": user.id,
        "full_name": user.full_name,
        "email": user.email,
        "phone": user.phone,
        "role": user.role,
        "preferred_language": user.preferred_language,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "organisation": org_data,
    }


def _parse_accepted_categories(raw_categories) -> list[str]:
    if not raw_categories:
        return []
    if isinstance(raw_categories, str):
        items = [item.strip() for item in raw_categories.split(",") if item.strip()]
    elif isinstance(raw_categories, list):
        items = [str(item).strip() for item in raw_categories if str(item).strip()]
    else:
        raise AuthError("accepted_food_categories must be a list of food categories.", 400)

    invalid = [item for item in items if item not in FOOD_CATEGORIES]
    if invalid:
        raise AuthError(
            f"Unsupported food categories: {', '.join(invalid)}.",
            status_code=400,
            code="invalid_food_category",
        )
    return items


def _build_optional_address(organisation: Organisation, payload: dict) -> Address | None:
    """Build an Address from postal fields if provided; reject manual coordinates."""
    address_payload = payload.get("address")
    if isinstance(address_payload, dict):
        source = address_payload
    else:
        source = {
            field: payload.get(field)
            for field in (*REQUIRED_POSTAL_FIELDS, "landmark")
            if payload.get(field)
        }

    if not source:
        return None

    if "latitude" in source or "longitude" in source:
        raise AuthError(
            "Latitude and longitude cannot be entered manually; enter a postal address instead.",
            status_code=400,
            code="manual_coordinates_not_allowed",
        )

    missing = [field for field in REQUIRED_POSTAL_FIELDS if not str(source.get(field, "")).strip()]
    if missing:
        raise AuthError(
            f"Missing address fields: {', '.join(missing)}.",
            status_code=400,
            code="incomplete_address",
        )

    return Address(
        organisation=organisation,
        building_or_org_name=str(source["building_or_org_name"]).strip(),
        street_address=str(source["street_address"]).strip(),
        area_locality=str(source["area_locality"]).strip(),
        landmark=str(source.get("landmark", "")).strip() or None,
        city=str(source["city"]).strip(),
        state=str(source["state"]).strip(),
        pin_code=str(source["pin_code"]).strip(),
        country=str(source.get("country") or "India").strip(),
        is_private=(organisation.org_type == "donor"),
    )


def register_user_and_organisation(payload: dict) -> User:
    """Register a donor or NGO user with an organisation profile inside one transaction."""
    if not isinstance(payload, dict):
        raise AuthError("Registration payload must be a JSON object or form data.", 400)

    role = str(payload.get("role", "")).strip().lower()
    if role == "admin":
        raise AuthError(
            "Administrator accounts cannot be publicly self-registered.",
            status_code=403,
            code="admin_registration_forbidden",
        )
    if role not in PUBLIC_REGISTER_ROLES:
        raise AuthError(
            "Role must be either 'donor' or 'ngo'.",
            status_code=400,
            code="invalid_role",
        )

    full_name = str(payload.get("full_name", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    phone = str(payload.get("phone", "")).strip()
    password = str(payload.get("password", ""))
    preferred_language = str(payload.get("preferred_language", "en")).strip().lower() or "en"
    organisation_name = str(payload.get("organisation_name", "")).strip()

    missing_fields = [
        name
        for name, value in (
            ("full_name", full_name),
            ("email", email),
            ("password", password),
            ("organisation_name", organisation_name),
        )
        if not value
    ]
    if missing_fields:
        raise AuthError(
            f"Missing required fields: {', '.join(missing_fields)}.",
            status_code=400,
            code="missing_fields",
        )

    if preferred_language not in SUPPORTED_LANGUAGES:
        raise AuthError(
            f"Language must be one of {', '.join(SUPPORTED_LANGUAGES)}.",
            status_code=400,
            code="invalid_language",
        )

    try:
        validate_strict_password(password)
    except ValueError as exc:
        raise AuthError(
            STRICT_PASSWORD_ERROR_MSG,
            status_code=400,
            code="weak_password",
        ) from exc

    if User.query.filter_by(email=email).first() is not None:
        raise AuthError(
            "An account with this email address already exists.",
            status_code=409,
            code="email_exists",
        )

    contact_phone = str(payload.get("contact_phone") or phone).strip()
    if not contact_phone:
        raise AuthError(
            "Contact phone number is required.",
            status_code=400,
            code="missing_phone",
        )

    raw_capacity = payload.get("max_capacity_portions")
    max_capacity: int | None = None
    if raw_capacity not in (None, ""):
        try:
            max_capacity = int(raw_capacity)
        except (TypeError, ValueError) as exc:
            raise AuthError("max_capacity_portions must be a positive whole number.", 400) from exc
        if max_capacity <= 0:
            raise AuthError("max_capacity_portions must be greater than 0.", 400)

    accepted_categories = _parse_accepted_categories(payload.get("accepted_food_categories"))

    try:
        user = User(
            full_name=full_name,
            email=email,
            phone=phone or contact_phone,
            role=role,
            preferred_language=preferred_language,
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        # NGOs always begin with verification_status='PENDING_VERIFICATION' until an Admin verifies.
        verification_status = "PENDING_VERIFICATION"
        organisation = Organisation(
            user_id=user.id,
            org_type=role,
            name=organisation_name,
            donor_category=(
                str(payload.get("donor_category", "")).strip() or None
                if role == "donor"
                else None
            ),
            registration_number=str(payload.get("registration_number", "")).strip() or None,
            contact_name=str(payload.get("contact_name") or full_name).strip(),
            contact_email=str(payload.get("contact_email") or email).strip().lower(),
            contact_phone=contact_phone,
            max_capacity_portions=max_capacity if role == "ngo" else None,
            accepted_food_categories=accepted_categories if role == "ngo" else [],
            verification_status=verification_status,
        )
        db.session.add(organisation)
        db.session.flush()

        address = _build_optional_address(organisation, payload)
        if address is not None:
            db.session.add(address)

        db.session.commit()
        return user
    except AuthError:
        db.session.rollback()
        raise
    except ValueError as exc:
        db.session.rollback()
        raise AuthError(str(exc), status_code=400, code="validation_error") from exc
    except Exception as exc:
        db.session.rollback()
        current_app.logger.exception("Unexpected registration error")
        raise AuthError("Unable to complete registration right now.", status_code=500) from exc


def create_admin_user(
    full_name: str,
    email: str,
    password: str,
    phone: str | None = None,
) -> User:
    """Create an administrator account internally (CLI/seeding only)."""
    normalized_email = (email or "").strip().lower()
    if User.query.filter_by(email=normalized_email).first() is not None:
        raise AuthError(
            "An account with this email address already exists.",
            status_code=409,
            code="email_exists",
        )

    try:
        admin = User(
            full_name=full_name,
            email=normalized_email,
            phone=phone,
            is_phone_verified=bool(phone),
            role="admin",
            preferred_language="en",
            is_active=True,
        )
        admin.set_password(password)
        db.session.add(admin)
        db.session.commit()
        return admin
    except ValueError as exc:
        db.session.rollback()
        raise AuthError(str(exc), status_code=400, code="validation_error") from exc


def authenticate_user(email: str, password: str) -> User:
    """Verify email and password safely without leaking account existence."""
    normalized_email = (email or "").strip().lower()
    if not normalized_email or not password:
        raise AuthError(
            "Email and password are required.",
            status_code=400,
            code="missing_credentials",
        )

    user = User.query.filter_by(email=normalized_email).first()
    if user is None or not user.check_password(password):
        raise AuthError(
            "Invalid email or password.",
            status_code=401,
            code="invalid_credentials",
        )

    if not user.is_active:
        raise AuthError(
            "This account is deactivated. Contact an administrator.",
            status_code=403,
            code="account_inactive",
        )

    return user
