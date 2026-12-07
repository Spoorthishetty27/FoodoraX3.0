"""Dual-channel OTP, verification-gated NGO/Donor onboarding, SLA tracking, and 2FA admin login."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import os
from pathlib import Path
import secrets
import smtplib
from typing import Any
import uuid

from flask import current_app, session, url_for
from flask_login import login_user
import requests
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from database import db
from database.models import (
    Address,
    DonorProfile,
    NGOVerificationAuditLog,
    NGOVerificationDocument,
    NGOProfile,
    Notification,
    OTPVerification,
    Organisation,
    STRICT_PASSWORD_ERROR_MSG,
    User,
    utc_now,
    validate_strict_password,
)
from modules.address_service import (
    LocationError,
    _validate_coordinates,
    geocode_postal_query,
)
from modules.authentication import create_admin_user, dashboard_endpoint_for_role, serialize_user
from modules.ngo_verification import ALLOWED_MIME_BY_EXT

OTP_TTL_MINUTES = 10
ADMIN_STEP1_TTL_MINUTES = 5

ADDITIONAL_DOC_TYPE_MAP = {
    "pan": "PAN",
    "pan card": "PAN",
    "govt id proof": "Govt ID Proof",
    "identity proof": "Govt ID Proof",
    "trust deed": "Trust Deed",
    "trust deed / society bylaws": "Trust Deed",
    "80g/12a": "80G/12A",
    "80g / 12a certificate": "80G/12A",
}


def normalize_additional_doc_type(raw_type: str | None) -> str:
    cleaned = (raw_type or "").strip()
    mapped = ADDITIONAL_DOC_TYPE_MAP.get(cleaned.lower())
    if not mapped:
        raise OnboardingError(
            "Supporting document type is required (PAN, Govt ID Proof, Trust Deed, or 80G/12A).",
            status_code=422,
            code="invalid_additional_doc_type",
        )
    return mapped


def static_admin_login(email: str, password: str) -> dict[str, Any]:
    """Validate submitted admin email and password directly against static config credentials."""
    norm_email = (email or "").strip().lower()
    expected_email = str(current_app.config.get("ADMIN_EMAIL", "admin@foodorax.org")).strip().lower()
    expected_pw = str(current_app.config.get("ADMIN_PASSWORD", "AdminSecurePassword123!"))

    if not norm_email or not password or norm_email != expected_email or not secrets.compare_digest(password, expected_pw):
        raise OnboardingError("Invalid administrator email or password.", 401, "invalid_credentials")

    admin_user = User.query.filter_by(email=expected_email, role="admin").first()
    if admin_user is None:
        try:
            admin_user = create_admin_user(
                full_name="Platform Administrator",
                email=expected_email,
                password=expected_pw,
            )
        except Exception:
            admin_user = User.query.filter_by(role="admin").first()

    if admin_user is not None:
        login_user(admin_user)
        session["admin_id"] = admin_user.id

    session["is_admin"] = True
    session["role"] = "admin"
    session.modified = True
    return {
        "success": True,
        "message": "Administrator authenticated.",
        "redirect_url": url_for("pages.admin_verifications_page"),
    }


class OnboardingError(Exception):
    """Domain error for OTP, verification-gated registration, and admin approval flows."""

    def __init__(self, message: str, status_code: int = 400, code: str = "onboarding_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_identifier(identifier: str, otp_type: str) -> str:
    """Normalize email or phone identifier consistently."""
    raw = (identifier or "").strip()
    if otp_type == "email":
        cleaned = raw.lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1]:
            raise OnboardingError("Please provide a valid email address.", 422, "invalid_email")
        return cleaned
    if otp_type == "phone":
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) == 10:
            return f"+91{digits}"
        if 10 < len(digits) <= 15:
            return f"+{digits}"
        raise OnboardingError(
            "Please provide a valid 10-digit phone number (or include country code).",
            status_code=422,
            code="invalid_phone",
        )
    raise OnboardingError("OTP type must be 'email' or 'phone'.", 400, "invalid_otp_type")


def _phone_lookup_variants(normalized_phone: str) -> set[str]:
    digits = "".join(ch for ch in normalized_phone if ch.isdigit())
    variants = {normalized_phone, digits}
    if len(digits) > 10:
        variants.add(digits[-10:])
        variants.add(f"+91{digits[-10:]}")
    return {v for v in variants if v}


def _store_verification_file(file_storage: FileStorage, prefix: str) -> tuple[str, str, str, int]:
    """Validate extension, size (<= 5MB), and magic bytes, then save to uploads/verification_docs/."""
    if file_storage is None or not file_storage.filename:
        raise OnboardingError("A supporting verification document is required.", 422, "missing_document")

    safe_name = secure_filename(file_storage.filename) or "document"
    if "." not in safe_name:
        raise OnboardingError("Document must have a valid extension (.pdf, .png, .jpg).", 422, "invalid_file_type")
    ext = safe_name.rsplit(".", 1)[-1].lower()
    allowed_exts = set(current_app.config.get("ALLOWED_UPLOAD_EXTENSIONS", {"pdf", "png", "jpg", "jpeg"}))
    if ext not in allowed_exts:
        raise OnboardingError(
            f"Unsupported file type '.{ext}'. Allowed: PDF, JPG, PNG.",
            status_code=422,
            code="invalid_file_type",
        )

    stream = file_storage.stream
    stream.seek(0, 2)
    size_bytes = stream.tell()
    stream.seek(0)
    max_bytes = int(current_app.config.get("MAX_CONTENT_LENGTH", 5 * 1024 * 1024))
    if size_bytes <= 0:
        raise OnboardingError("Uploaded file cannot be empty.", 422, "empty_document")
    if size_bytes > max_bytes:
        raise OnboardingError("Uploaded document must be 5 MB or smaller.", 413, "document_too_large")

    header = stream.read(16)
    stream.seek(0)
    if ext == "pdf" and not header.startswith(b"%PDF"):
        raise OnboardingError("Uploaded PDF file appears invalid.", 422, "invalid_file_content")
    if ext == "png" and not header.startswith(b"\x89PNG\r\n\x1a\n"):
        raise OnboardingError("Uploaded PNG file appears invalid.", 422, "invalid_file_content")
    if ext in {"jpg", "jpeg"} and not header.startswith(b"\xff\xd8"):
        raise OnboardingError("Uploaded JPEG file appears invalid.", 422, "invalid_file_content")

    mime = (file_storage.mimetype or "").strip().lower()
    expected_mimes = ALLOWED_MIME_BY_EXT.get(ext, set())
    resolved_mime = mime if mime in expected_mimes else next(iter(expected_mimes), "application/octet-stream")

    docs_dir = Path(current_app.config["VERIFICATION_DOCS_FOLDER"])
    docs_dir.mkdir(parents=True, exist_ok=True)
    stored_filename = f"{prefix}_{uuid.uuid4().hex}.{ext}"
    target = (docs_dir / stored_filename).resolve()
    if docs_dir.resolve() not in target.parents:
        raise OnboardingError("Invalid storage destination.", 400)
    file_storage.save(str(target))
    return stored_filename, safe_name[:255], resolved_mime, size_bytes


# ---------------------------------------------------------------------------
# Dual-Channel OTP Generation, Delivery & Verification
# ---------------------------------------------------------------------------

def _deliver_otp_externally(otp_type: str, norm_id: str, raw_code: str) -> str:
    """Attempt real Email/SMS delivery when provider env vars are configured; else 'demo'."""
    if otp_type == "email":
        smtp_host = os.getenv("SMTP_HOST", "").strip()
        smtp_user = os.getenv("SMTP_USER", "").strip()
        smtp_pass = os.getenv("SMTP_PASSWORD", "").strip()
        if smtp_host and smtp_user and smtp_pass:
            try:
                smtp_port = int(os.getenv("SMTP_PORT", "587"))
                sender = os.getenv("SMTP_FROM", smtp_user).strip() or smtp_user
                msg = EmailMessage()
                msg["Subject"] = "FoodoraX Verification Code"
                msg["From"] = sender
                msg["To"] = norm_id
                msg.set_content(
                    f"Your FoodoraX 6-digit verification code is: {raw_code}\n"
                    f"It expires in {OTP_TTL_MINUTES} minutes."
                )
                if smtp_port == 465:
                    with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=5) as server:
                        server.login(smtp_user, smtp_pass)
                        server.send_message(msg)
                else:
                    with smtplib.SMTP(smtp_host, smtp_port, timeout=5) as server:
                        server.starttls()
                        server.login(smtp_user, smtp_pass)
                        server.send_message(msg)
                return "email_smtp"
            except Exception as exc:
                current_app.logger.warning("SMTP OTP delivery failed; using demo fallback: %s", exc)
        return "demo"

    if otp_type == "phone":
        tw_sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
        tw_tok = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
        tw_from = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
        if tw_sid and tw_tok and tw_from:
            try:
                resp = requests.post(
                    f"https://api.twilio.com/2010-04-01/Accounts/{tw_sid}/Messages.json",
                    auth=(tw_sid, tw_tok),
                    data={
                        "From": tw_from,
                        "To": norm_id,
                        "Body": f"Your FoodoraX 6-digit OTP is {raw_code}. Valid for {OTP_TTL_MINUTES} mins.",
                    },
                    timeout=5,
                )
                if 200 <= resp.status_code < 300:
                    return "sms_twilio"
                current_app.logger.warning("Twilio SMS status %s; using demo fallback", resp.status_code)
            except Exception as exc:
                current_app.logger.warning("Twilio SMS delivery failed; using demo fallback: %s", exc)

        fast2sms_key = os.getenv("FAST2SMS_API_KEY", "").strip()
        if fast2sms_key:
            try:
                digits = "".join(ch for ch in norm_id if ch.isdigit())[-10:]
                resp = requests.post(
                    "https://www.fast2sms.com/dev/bulkV2",
                    headers={"authorization": fast2sms_key},
                    json={"route": "q", "message": f"Your FoodoraX OTP is {raw_code}.", "numbers": digits},
                    timeout=5,
                )
                if 200 <= resp.status_code < 300:
                    return "sms_fast2sms"
            except Exception as exc:
                current_app.logger.warning("Fast2SMS delivery failed; using demo fallback: %s", exc)
        return "demo"

    return "demo"


def send_otp_code(
    *,
    identifier: str,
    otp_type: str,
    purpose: str = "registration",
    log_prefix: str = "[DEV OTP]",
    return_metadata: bool = False,
) -> str | tuple[str, str]:
    """Create and store a 6-digit hashed OTP (10-min TTL), send if configured, and log."""
    norm_id = normalize_identifier(identifier, otp_type)
    raw_code = f"{100000 + secrets.randbelow(900000)}"

    # Expire any prior unused tokens for the same identifier + channel + purpose
    OTPVerification.query.filter_by(
        identifier=norm_id, otp_type=otp_type, purpose=purpose, is_used=False
    ).update({"is_used": True})

    token = OTPVerification(
        identifier=norm_id,
        otp_type=otp_type,
        purpose=purpose,
        expires_at=utc_now() + timedelta(minutes=OTP_TTL_MINUTES),
        is_used=False,
    )
    token.set_otp(raw_code)
    db.session.add(token)
    db.session.commit()

    delivery_mode = _deliver_otp_externally(otp_type, norm_id, raw_code)
    print(f"{log_prefix} Sent to {norm_id} ({otp_type}, mode={delivery_mode}): {raw_code}")
    if return_metadata:
        return raw_code, delivery_mode
    return raw_code


def verify_otp_code(
    *,
    identifier: str,
    otp_type: str,
    raw_code: str,
    purpose: str = "registration",
) -> str:
    """Validate a 6-digit OTP against active unexpired tokens; mark single-use."""
    norm_id = normalize_identifier(identifier, otp_type)
    code = (raw_code or "").strip()
    if len(code) != 6 or not code.isdigit():
        raise OnboardingError("Enter the 6-digit verification code.", 401, "invalid_otp")

    tokens = (
        OTPVerification.query.filter_by(
            identifier=norm_id, otp_type=otp_type, purpose=purpose, is_used=False
        )
        .order_by(OTPVerification.created_at.desc())
        .all()
    )
    now = utc_now()
    for token in tokens:
        if token.verify_otp(code, now=now):
            token.is_used = True
            db.session.commit()
            return norm_id

    raise OnboardingError("Invalid or expired OTP. Please try again.", 401, "invalid_otp")


def mark_session_otp_verified(otp_type: str, normalized_identifier: str) -> None:
    verified = dict(session.get("verified_otps") or {})
    verified[otp_type] = normalized_identifier
    session["verified_otps"] = verified
    session.modified = True


def _ensure_dual_otp_verified(email: str, phone: str) -> tuple[str, str]:
    norm_email = normalize_identifier(email, "email")
    norm_phone = normalize_identifier(phone, "phone")
    verified = session.get("verified_otps") or {}
    if verified.get("email") != norm_email:
        raise OnboardingError(
            "Please verify your official email address via OTP before submitting.",
            status_code=422,
            code="email_otp_required",
        )
    if verified.get("phone") != norm_phone:
        raise OnboardingError(
            "Please verify your official phone number via OTP before submitting.",
            status_code=422,
            code="phone_otp_required",
        )
    return norm_email, norm_phone


# ---------------------------------------------------------------------------
# Unified OTP-Based Login (NGO + Food Donor)
# ---------------------------------------------------------------------------

def _find_account_for_login(role: str, channel: str, identifier: str) -> tuple[User, str]:
    """Find registered User and verification_status for NGO or Donor login."""
    if role not in {"ngo", "donor"}:
        raise OnboardingError("Login role must be 'ngo' or 'donor'.", 400, "invalid_role")

    norm_id = normalize_identifier(identifier, channel)
    user: User | None = None
    status = "pending_approval"

    if role == "ngo":
        if channel == "email":
            prof = NGOProfile.query.filter_by(official_email=norm_id).first()
        else:
            variants = _phone_lookup_variants(norm_id)
            prof = NGOProfile.query.filter(NGOProfile.contact_phone.in_(variants)).first()
        if prof is not None:
            user = prof.user
            status = prof.verification_status
        else:
            if channel == "email":
                user = User.query.filter_by(email=norm_id, role="ngo").first()
            else:
                variants = _phone_lookup_variants(norm_id)
                user = User.query.filter(User.role == "ngo", User.phone.in_(variants)).first()
            if user and user.organisation:
                status = user.organisation.verification_status
    else:
        if channel == "email":
            prof = DonorProfile.query.filter_by(business_email=norm_id).first()
        else:
            variants = _phone_lookup_variants(norm_id)
            prof = DonorProfile.query.filter(DonorProfile.official_phone.in_(variants)).first()
        if prof is not None:
            user = prof.user
            status = prof.verification_status
        else:
            if channel == "email":
                user = User.query.filter_by(email=norm_id, role="donor").first()
            else:
                variants = _phone_lookup_variants(norm_id)
                user = User.query.filter(User.role == "donor", User.phone.in_(variants)).first()
            if user and user.organisation:
                status = user.organisation.verification_status

    if user is None or not user.is_active:
        label = "email" if channel == "email" else "phone number"
        raise OnboardingError(
            f"No registered {role} account found with this {label}.",
            status_code=404,
            code="account_not_found",
        )

    if str(status).lower() in {"rejected", "suspended"}:
        raise OnboardingError(
            "Account application was rejected. Please contact support.",
            status_code=403,
            code="account_rejected",
        )

    return user, status


def send_unified_login_otp(role: str, channel: str, identifier: str) -> dict[str, Any]:
    """Validate NGO/Donor account and dispatch a 6-digit login OTP."""
    norm_id = normalize_identifier(identifier, channel)
    _user, status = _find_account_for_login(role, channel, norm_id)
    code, delivery_mode = send_otp_code(
        identifier=norm_id,
        otp_type=channel,
        purpose="login",
        log_prefix=f"[DEV LOGIN OTP] Role: {role} | Target: {norm_id} | OTP:",
        return_metadata=True,
    )
    print(f"[DEV LOGIN OTP] Role: {role} | Target: {norm_id} | OTP: {code}")
    resp: dict[str, Any] = {
        "success": True,
        "message": "OTP sent successfully",
        "verification_status": status,
        "delivery_mode": delivery_mode,
    }
    if delivery_mode == "demo" and not current_app.config.get("DISABLE_DEMO_OTP", False):
        resp["demo_otp"] = code
    return resp


def verify_unified_login_otp(role: str, channel: str, identifier: str, otp: str) -> dict[str, Any]:
    """Verify login OTP, establish session, and return dashboard redirect URL."""
    norm_id = verify_otp_code(
        identifier=identifier,
        otp_type=channel,
        raw_code=otp,
        purpose="login",
    )
    user, status = _find_account_for_login(role, channel, norm_id)
    login_user(user)
    session["user_id"] = user.id
    session["role"] = user.role
    session.modified = True

    return {
        "success": True,
        "message": "Login successful.",
        "user": serialize_user(user),
        "verification_status": status,
        "redirect_url": url_for(dashboard_endpoint_for_role(user.role)),
    }


# ---------------------------------------------------------------------------
# Two-Step Admin Login (Email + Password -> Phone OTP)
# ---------------------------------------------------------------------------

def admin_login_step1(email: str, password: str) -> dict[str, Any]:
    """Verify admin email + password and issue a phone OTP without granting full session."""
    norm_email = (email or "").strip().lower()
    if not norm_email or not password:
        raise OnboardingError("Email and password are required.", 400, "missing_credentials")

    admin = User.query.filter_by(email=norm_email, role="admin").first()
    if admin is None or not admin.check_password(password):
        raise OnboardingError("Invalid administrator email or password.", 401, "invalid_credentials")
    if not admin.is_active:
        raise OnboardingError("This administrator account is deactivated.", 403, "account_inactive")
    if not admin.phone:
        raise OnboardingError(
            "Administrator phone number is not configured for OTP verification.",
            status_code=400,
            code="admin_phone_missing",
        )

    norm_phone = normalize_identifier(admin.phone, "phone")
    session["pending_admin_id"] = admin.id
    session["admin_step1_at"] = utc_now().isoformat()
    session.pop("admin_otp_verified", None)
    session.modified = True

    code, delivery_mode = send_otp_code(
        identifier=norm_phone,
        otp_type="phone",
        purpose="admin_login",
        log_prefix=f"[DEV ADMIN OTP] Phone: {norm_phone} | OTP:",
        return_metadata=True,
    )
    print(f"[DEV ADMIN OTP] Phone: {norm_phone} | OTP: {code}")
    masked_phone = f"{'*' * max(0, len(norm_phone) - 4)}{norm_phone[-4:]}"
    resp: dict[str, Any] = {
        "success": True,
        "message": f"Step 1 verified. Enter the 6-digit OTP sent to {masked_phone}.",
        "masked_phone": masked_phone,
        "delivery_mode": delivery_mode,
    }
    if delivery_mode == "demo" and not current_app.config.get("DISABLE_DEMO_OTP", False):
        resp["demo_otp"] = code
    return resp


def admin_login_step2(otp: str) -> dict[str, Any]:
    """Verify pending admin's phone OTP and grant full admin session."""
    pending_id = session.get("pending_admin_id")
    step1_iso = session.get("admin_step1_at")
    if not pending_id or not step1_iso:
        raise OnboardingError(
            "Step 1 email and password verification expired. Please sign in again.",
            status_code=401,
            code="admin_step1_required",
        )

    step1_at = _to_utc(datetime.fromisoformat(step1_iso))
    if utc_now() - step1_at > timedelta(minutes=ADMIN_STEP1_TTL_MINUTES):
        session.pop("pending_admin_id", None)
        session.pop("admin_step1_at", None)
        raise OnboardingError(
            "Admin login session timed out (5 minutes). Start from Step 1 again.",
            status_code=401,
            code="admin_step1_expired",
        )

    admin = db.session.get(User, int(pending_id))
    if admin is None or admin.role != "admin" or not admin.is_active or not admin.phone:
        raise OnboardingError("Invalid pending administrator account.", 401, "invalid_admin")

    verify_otp_code(
        identifier=admin.phone,
        otp_type="phone",
        raw_code=otp,
        purpose="admin_login",
    )

    session.pop("pending_admin_id", None)
    session.pop("admin_step1_at", None)
    login_user(admin)
    session["admin_id"] = admin.id
    session["role"] = "admin"
    session["admin_otp_verified"] = True
    session.modified = True

    return {
        "success": True,
        "message": "Administrator verified and signed in.",
        "redirect_url": url_for("pages.admin_verifications_page"),
    }


# ---------------------------------------------------------------------------
# Multi-Step NGO & Donor Registration (Dual OTP + Documents + Strict Password)
# ---------------------------------------------------------------------------

def register_ngo_onboarding(
    payload: dict,
    *,
    cert_file: FileStorage | None,
    supporting_file: FileStorage | None = None,
) -> tuple[User, Organisation, NGOProfile]:
    """Register an NGO after dual-OTP verification, strict password check, and certificate upload."""
    org_name = str(payload.get("org_name") or payload.get("organisation_name") or "").strip()
    reg_number = str(payload.get("reg_number") or payload.get("registration_number") or "").strip()
    email = str(payload.get("official_email") or payload.get("email") or "").strip().lower()
    phone = str(payload.get("contact_phone") or payload.get("phone") or "").strip()
    password = str(payload.get("password") or "")
    contact_name = str(payload.get("contact_name") or payload.get("full_name") or org_name).strip()

    if not org_name or not reg_number or not email or not phone or not password:
        raise OnboardingError(
            "Organisation name, registration number, official email, phone, and password are required.",
            status_code=422,
            code="missing_fields",
        )

    try:
        validate_strict_password(password)
    except ValueError as exc:
        raise OnboardingError(STRICT_PASSWORD_ERROR_MSG, 400, "weak_password") from exc

    norm_email, norm_phone = _ensure_dual_otp_verified(email, phone)

    if User.query.filter_by(email=norm_email).first() or NGOProfile.query.filter_by(official_email=norm_email).first():
        raise OnboardingError("An account with this email already exists.", 409, "email_exists")
    if NGOProfile.query.filter_by(contact_phone=norm_phone).first():
        raise OnboardingError("An NGO with this phone number already exists.", 409, "phone_exists")

    if supporting_file is None or not supporting_file.filename:
        raise OnboardingError(
            "Uploading a supporting document (PAN/Govt ID/Trust Deed) is required.",
            status_code=422,
            code="missing_additional_doc",
        )
    doc_type_clean = normalize_additional_doc_type(payload.get("additional_doc_type"))

    saved_files: list[Path] = []
    try:
        cert_stored, cert_orig, cert_mime, cert_size = _store_verification_file(cert_file, "ngo_cert")
        saved_files.append(Path(current_app.config["VERIFICATION_DOCS_FOLDER"]) / cert_stored)

        addl_stored, addl_orig, addl_mime, addl_size = _store_verification_file(supporting_file, "ngo_addl")
        saved_files.append(Path(current_app.config["VERIFICATION_DOCS_FOLDER"]) / addl_stored)

        now = utc_now()
        sla_deadline = now + timedelta(hours=2)

        user = User(
            full_name=contact_name,
            email=norm_email,
            phone=norm_phone,
            is_phone_verified=True,
            role="ngo",
            preferred_language="en",
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        org = Organisation(
            user_id=user.id,
            org_type="ngo",
            ngo_type=str(payload.get("ngo_type") or "trust").strip().lower(),
            name=org_name,
            registration_number=reg_number,
            gov_reg_number=reg_number,
            certificate_file=cert_stored,
            description=str(payload.get("description") or "").strip() or None,
            contact_name=contact_name,
            contact_email=norm_email,
            contact_phone=norm_phone,
            max_capacity_portions=int(payload["max_capacity_portions"])
            if str(payload.get("max_capacity_portions") or "").isdigit()
            and int(payload["max_capacity_portions"]) > 0
            else 100,
            accepted_food_categories=["prepared_meal", "cooked_staples"],
            verification_status="PENDING_VERIFICATION",
            submitted_at=now,
            sla_deadline=sla_deadline,
        )
        db.session.add(org)
        db.session.flush()

        # Optional postal address if provided
        city = str(payload.get("city") or "").strip()
        if city:
            addr = Address(
                organisation_id=org.id,
                building_or_org_name=org_name,
                street_address=str(payload.get("street_address") or org_name).strip(),
                area_locality=str(payload.get("area_locality") or city).strip(),
                city=city,
                state=str(payload.get("state") or "Karnataka").strip(),
                pin_code=str(payload.get("pin_code") or "560001").strip(),
                country="India",
                is_private=False,
            )
            geo = geocode_postal_query(addr.to_geocoding_query())
            if geo["status"] == "resolved":
                addr.set_internal_coordinates(
                    geo["latitude"], geo["longitude"], geo["provider"], geo.get("formatted_address")
                )
            db.session.add(addr)

        doc = NGOVerificationDocument(
            organisation_id=org.id,
            document_type="registration_certificate",
            original_filename=cert_orig,
            stored_filename=cert_stored,
            mime_type=cert_mime,
            file_size_bytes=cert_size,
            review_status="PENDING_VERIFICATION",
        )
        db.session.add(doc)

        addl_doc_record = NGOVerificationDocument(
            organisation_id=org.id,
            document_type="pan_or_tax" if doc_type_clean == "PAN" else ("section_12a_80g" if doc_type_clean == "80G/12A" else ("trust_deed" if doc_type_clean == "Trust Deed" else "other")),
            original_filename=addl_orig,
            stored_filename=addl_stored,
            mime_type=addl_mime,
            file_size_bytes=addl_size,
            review_status="PENDING_VERIFICATION",
        )
        db.session.add(addl_doc_record)

        ngo_profile = NGOProfile(
            user_id=user.id,
            organisation_id=org.id,
            org_name=org_name,
            reg_number=reg_number,
            official_email=norm_email,
            is_email_verified=True,
            contact_phone=norm_phone,
            is_phone_verified=True,
            certificate_doc_path=cert_stored,
            certificate_doc_url=cert_stored,
            additional_doc_type=doc_type_clean,
            additional_doc_path=addl_stored,
            supporting_doc_url=addl_stored,
            verification_status="pending",
            is_authorized=False,
            submitted_at=now,
            sla_deadline=sla_deadline,
        )
        db.session.add(ngo_profile)

        db.session.add(
            NGOVerificationAuditLog(
                organisation_id=org.id,
                actor_user_id=user.id,
                action="submitted",
                previous_status=None,
                new_status="PENDING_VERIFICATION",
                notes="Express 2-hour SLA onboarding submitted with dual-OTP verification.",
            )
        )
        db.session.add(
            Notification(
                user_id=user.id,
                title="NGO Registration Received (2-Hour SLA)",
                message="Your NGO certificates have been received and queued for verification.",
                category="verification",
                related_entity_type="organisation",
                related_entity_id=org.id,
            )
        )

        db.session.commit()
        session.pop("verified_otps", None)
        return user, org, ngo_profile
    except OnboardingError:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        raise
    except ValueError as exc:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        raise OnboardingError(str(exc), 422, "validation_error") from exc
    except Exception as exc:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        current_app.logger.exception("NGO onboarding failed")
        raise OnboardingError("Unable to complete NGO registration.", 500) from exc


def register_donor_onboarding(
    payload: dict,
    *,
    proof_file: FileStorage | None,
) -> tuple[User, Organisation, DonorProfile]:
    """Register a Food Donor/Hotel after dual-OTP, map/GPS bounds check, strict password, and proof upload."""
    business_name = str(payload.get("business_name") or payload.get("organisation_name") or "").strip()
    address_text = str(payload.get("address") or payload.get("street_address") or "").strip()
    pincode = str(payload.get("pincode") or payload.get("pin_code") or "").strip()
    phone = str(payload.get("official_phone") or payload.get("phone") or "").strip()
    email = str(payload.get("business_email") or payload.get("email") or "").strip().lower()
    website_url = str(payload.get("website_url") or "").strip() or None
    password = str(payload.get("password") or "")
    contact_name = str(payload.get("contact_name") or payload.get("full_name") or business_name).strip()
    landmark_notes = str(payload.get("landmark_notes") or "").strip() or None

    if not business_name or not address_text or not pincode or not phone or not email or not password:
        raise OnboardingError(
            "Business name, address, pincode, official phone, business email, and password are required.",
            status_code=422,
            code="missing_fields",
        )

    try:
        validate_strict_password(password)
    except ValueError as exc:
        raise OnboardingError(STRICT_PASSWORD_ERROR_MSG, 400, "weak_password") from exc

    norm_email, norm_phone = _ensure_dual_otp_verified(email, phone)

    if User.query.filter_by(email=norm_email).first() or DonorProfile.query.filter_by(business_email=norm_email).first():
        raise OnboardingError("An account with this email already exists.", 409, "email_exists")
    if DonorProfile.query.filter_by(official_phone=norm_phone).first():
        raise OnboardingError("A donor with this phone number already exists.", 409, "phone_exists")

    # Validate coordinates if provided from map/GPS picker (reject (0,0) and invalid ranges)
    lat_val = None
    lon_val = None
    accuracy_val = None
    if payload.get("latitude") not in (None, "") or payload.get("longitude") not in (None, ""):
        try:
            lat_val, lon_val = _validate_coordinates(payload.get("latitude"), payload.get("longitude"))
        except LocationError as err:
            raise OnboardingError(err.message, err.status_code, err.code) from err
        if abs(lat_val) < 0.0001 and abs(lon_val) < 0.0001:
            raise OnboardingError("Invalid (0, 0) map coordinates; pick your actual location.", 422, "invalid_coordinates")
    if payload.get("location_accuracy_meters") not in (None, ""):
        try:
            accuracy_val = float(payload["location_accuracy_meters"])
        except (TypeError, ValueError):
            accuracy_val = None

    saved_files: list[Path] = []
    try:
        proof_stored, _, _, _ = _store_verification_file(proof_file, "donor_proof")
        saved_files.append(Path(current_app.config["VERIFICATION_DOCS_FOLDER"]) / proof_stored)

        user = User(
            full_name=contact_name,
            email=norm_email,
            phone=norm_phone,
            is_phone_verified=True,
            role="donor",
            preferred_language="en",
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        org = Organisation(
            user_id=user.id,
            org_type="donor",
            name=business_name,
            donor_category=str(payload.get("donor_category") or "restaurant").strip(),
            website=website_url,
            contact_name=contact_name,
            contact_email=norm_email,
            contact_phone=norm_phone,
            verification_status="PENDING_VERIFICATION",
        )
        db.session.add(org)
        db.session.flush()

        formatted_addr = str(payload.get("formatted_address") or address_text).strip()
        addr = Address(
            organisation_id=org.id,
            building_or_org_name=business_name,
            street_address=address_text,
            area_locality=str(payload.get("area_locality") or pincode).strip(),
            landmark=landmark_notes,
            city=str(payload.get("city") or "Bengaluru").strip(),
            state=str(payload.get("state") or "Karnataka").strip(),
            pin_code=pincode,
            country="India",
            is_private=True,
        )
        if lat_val is not None and lon_val is not None:
            addr.set_internal_coordinates(lat_val, lon_val, "map_pin", formatted_addr)
        else:
            geo = geocode_postal_query(f"{address_text}, {pincode}, India")
            if geo["status"] == "resolved":
                addr.set_internal_coordinates(
                    geo["latitude"], geo["longitude"], geo["provider"], geo.get("formatted_address")
                )
                lat_val, lon_val = geo["latitude"], geo["longitude"]
        db.session.add(addr)

        donor_profile = DonorProfile(
            user_id=user.id,
            organisation_id=org.id,
            business_name=business_name,
            address=address_text,
            pincode=pincode,
            latitude=lat_val,
            longitude=lon_val,
            formatted_address=formatted_addr,
            landmark_notes=landmark_notes,
            location_accuracy_meters=accuracy_val,
            official_phone=norm_phone,
            is_phone_verified=True,
            business_email=norm_email,
            is_email_verified=True,
            website_url=website_url,
            business_proof_doc_url=proof_stored,
            verification_status="pending_approval",
        )
        db.session.add(donor_profile)

        db.session.commit()
        session.pop("verified_otps", None)
        return user, org, donor_profile
    except OnboardingError:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        raise
    except ValueError as exc:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        raise OnboardingError(str(exc), 422, "validation_error") from exc
    except Exception as exc:
        db.session.rollback()
        for fp in saved_files:
            fp.unlink(missing_ok=True)
        current_app.logger.exception("Donor onboarding failed")
        raise OnboardingError("Unable to complete donor registration.", 500) from exc


# ---------------------------------------------------------------------------
# Express 2-Hour NGO SLA Tracker & Admin Review Decisions
# ---------------------------------------------------------------------------

def get_ngo_sla_status(org: Organisation | None, profile: NGOProfile | None = None) -> dict[str, Any]:
    """Compute remaining SLA seconds, 3-stage tracker state, and status for an NGO."""
    now = utc_now()
    submitted_at = (
        (profile.submitted_at if profile and profile.submitted_at else None)
        or (org.submitted_at if org and org.submitted_at else None)
        or (org.created_at if org else now)
    )
    submitted_utc = _to_utc(submitted_at)
    sla_deadline = (
        (profile.sla_deadline if profile and profile.sla_deadline else None)
        or (org.sla_deadline if org and org.sla_deadline else None)
        or (submitted_utc + timedelta(hours=2))
    )
    deadline_utc = _to_utc(sla_deadline)

    raw_status = (
        profile.verification_status
        if profile is not None
        else (org.verification_status if org else "PENDING_VERIFICATION")
    )
    is_verified = (org and org.verification_status == "VERIFIED") or raw_status == "approved"
    is_rejected = (org and org.verification_status == "REJECTED") or raw_status == "rejected"

    remaining_seconds = max(0, int((deadline_utc - now).total_seconds()))

    if is_verified:
        simple_status = "verified"
        stage_number = 3
        stage_label = "Admin Clearance & Claiming Rights Activated"
        expired_to_human_review = False
    elif is_rejected:
        simple_status = "rejected"
        stage_number = 3
        stage_label = "Application Rejected"
        expired_to_human_review = False
    else:
        simple_status = "pending"
        stage_number = 2
        stage_label = (
            "Under final human review"
            if remaining_seconds == 0
            else "Automated OCR & Entity Cross-Check"
        )
        expired_to_human_review = remaining_seconds == 0

    return {
        "status": simple_status,
        "raw_status": org.verification_status if org else raw_status,
        "stage_number": stage_number,
        "stage": stage_label,
        "remaining_seconds": remaining_seconds,
        "expired_to_human_review": expired_to_human_review,
        "submitted_at": submitted_utc.isoformat(),
        "sla_deadline": deadline_utc.isoformat(),
        "verified_at": (
            org.verified_at.isoformat() if org and org.verified_at else None
        ),
    }


def _find_ngo_and_org(ngo_id: int) -> tuple[Organisation | None, NGOProfile | None]:
    prof = db.session.get(NGOProfile, ngo_id)
    if prof is not None:
        return prof.organisation, prof
    org = db.session.get(Organisation, ngo_id)
    if org is not None and org.org_type == "ngo":
        prof = NGOProfile.query.filter_by(organisation_id=org.id).first()
        return org, prof
    return None, None


def _find_donor_and_org(donor_id: int) -> tuple[Organisation | None, DonorProfile | None]:
    prof = db.session.get(DonorProfile, donor_id)
    if prof is not None:
        return prof.organisation, prof
    org = db.session.get(Organisation, donor_id)
    if org is not None and org.org_type == "donor":
        prof = DonorProfile.query.filter_by(organisation_id=org.id).first()
        return org, prof
    return None, None


def admin_approve_entity(admin_user: User | None, entity_type: str, entity_id: int, notes: str | None = None):
    """Approve an NGO or Donor application and unlock claiming/listing."""
    now = utc_now()
    admin_id = admin_user.id if (admin_user is not None and getattr(admin_user, "id", None)) else None
    if entity_type == "ngo":
        org, prof = _find_ngo_and_org(entity_id)
        if org is None and prof is None:
            raise OnboardingError("NGO record not found.", 404, "not_found")
        if prof is not None:
            has_cert = bool((prof.certificate_doc_path or prof.certificate_doc_url or "").strip())
            has_addl = bool((prof.additional_doc_path or prof.supporting_doc_url or "").strip())
            if not has_cert or not has_addl:
                raise OnboardingError(
                    "Both the NGO registration certificate and supporting document are required before approval.",
                    status_code=422,
                    code="missing_required_documents",
                )
        if org is not None:
            prev = org.verification_status
            org.verification_status = "VERIFIED"
            org.verified_by_admin_id = admin_id
            org.verified_at = now
            org.is_active = True
            org.is_available = True
            org.verification_notes = notes or "Approved as Authorized NGO via Admin Verification Panel."
            for doc in org.verification_documents:
                doc.review_status = "VERIFIED"
                doc.reviewed_by_admin_id = admin_id
                doc.reviewed_at = now
            if admin_id is not None:
                db.session.add(
                    NGOVerificationAuditLog(
                        organisation_id=org.id,
                        actor_user_id=admin_id,
                        action="approved",
                        previous_status=prev,
                        new_status="VERIFIED",
                        notes=org.verification_notes,
                    )
                )
            db.session.add(
                Notification(
                    user_id=org.user_id,
                    title="NGO Verified — Claiming Unlocked",
                    message="Your NGO certificate has been verified. You can now claim surplus meals.",
                    category="verification",
                    related_entity_type="organisation",
                    related_entity_id=org.id,
                )
            )
        if prof is not None:
            prof.verification_status = "approved"
            prof.is_authorized = True
            prof.verified_at = now
            prof.rejection_reason = None
        db.session.commit()
        return org or prof

    if entity_type == "donor":
        org, prof = _find_donor_and_org(entity_id)
        if org is None and prof is None:
            raise OnboardingError("Donor record not found.", 404, "not_found")
        if org is not None:
            org.verification_status = "VERIFIED"
            org.verified_by_admin_id = admin_id
            org.verified_at = now
            org.is_active = True
            org.verification_notes = notes or "Approved via Admin Verification Panel."
            db.session.add(
                Notification(
                    user_id=org.user_id,
                    title="Donor Account Approved",
                    message="Your food donor account is verified. You can now post surplus meals.",
                    category="verification",
                    related_entity_type="organisation",
                    related_entity_id=org.id,
                )
            )
        if prof is not None:
            prof.verification_status = "approved"
            prof.rejection_reason = None
        db.session.commit()
        return org or prof

    raise OnboardingError("Entity type must be 'ngo' or 'donor'.", 400, "invalid_type")


def admin_reject_entity(admin_user: User | None, entity_type: str, entity_id: int, reason: str):
    """Reject an NGO or Donor application with mandatory feedback."""
    cleaned = (reason or "").strip()
    if not cleaned:
        raise OnboardingError("Rejection reason is required.", 422, "reason_required")

    now = utc_now()
    admin_id = admin_user.id if (admin_user is not None and getattr(admin_user, "id", None)) else None
    if entity_type == "ngo":
        org, prof = _find_ngo_and_org(entity_id)
        if org is None and prof is None:
            raise OnboardingError("NGO record not found.", 404, "not_found")
        if org is not None:
            prev = org.verification_status
            org.verification_status = "REJECTED"
            org.verification_notes = cleaned
            org.verified_by_admin_id = admin_id
            org.verified_at = now
            if admin_id is not None:
                db.session.add(
                    NGOVerificationAuditLog(
                        organisation_id=org.id,
                        actor_user_id=admin_id,
                        action="rejected",
                        previous_status=prev,
                        new_status="REJECTED",
                        notes=cleaned,
                    )
                )
        if prof is not None:
            prof.verification_status = "rejected"
            prof.is_authorized = False
            prof.rejection_reason = cleaned
        db.session.commit()
        return org or prof

    if entity_type == "donor":
        org, prof = _find_donor_and_org(entity_id)
        if org is None and prof is None:
            raise OnboardingError("Donor record not found.", 404, "not_found")
        if org is not None:
            org.verification_status = "REJECTED"
            org.verification_notes = cleaned
            org.verified_by_admin_id = admin_id
            org.verified_at = now
        if prof is not None:
            prof.verification_status = "rejected"
            prof.rejection_reason = cleaned
        db.session.commit()
        return org or prof

    raise OnboardingError("Entity type must be 'ngo' or 'donor'.", 400, "invalid_type")


def admin_flag_entity(admin_user: User | None, entity_type: str, entity_id: int, notes: str):
    """Flag an NGO or Donor application as needing clarification/info."""
    cleaned = (notes or "").strip() or "Additional clarification requested by admin."
    admin_id = admin_user.id if (admin_user is not None and getattr(admin_user, "id", None)) else None
    if entity_type == "ngo":
        org, prof = _find_ngo_and_org(entity_id)
        if org is None and prof is None:
            raise OnboardingError("NGO record not found.", 404, "not_found")
        if org is not None:
            prev = org.verification_status
            org.verification_status = "UNDER_REVIEW"
            org.verification_notes = cleaned
            if admin_id is not None:
                db.session.add(
                    NGOVerificationAuditLog(
                        organisation_id=org.id,
                        actor_user_id=admin_id,
                        action="flagged_needs_info",
                        previous_status=prev,
                        new_status="UNDER_REVIEW",
                        notes=cleaned,
                    )
                )
        if prof is not None:
            prof.verification_status = "needs_info"
            prof.is_authorized = False
            prof.rejection_reason = cleaned
        db.session.commit()
        return org or prof

    raise OnboardingError("Flagging is supported for NGO records.", 400)


def get_verification_doc_path(stored_filename: str) -> Path:
    """Resolve a stored verification document path safely across both upload folders."""
    safe = Path(stored_filename).name
    for key in ("VERIFICATION_DOCS_FOLDER", "UPLOAD_FOLDER"):
        folder = Path(current_app.config[key]).resolve()
        candidate = (folder / safe).resolve()
        if folder in candidate.parents and candidate.is_file():
            return candidate
    raise OnboardingError("Verification document file not found.", 404, "file_not_found")
