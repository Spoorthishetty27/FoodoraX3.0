"""NGO registration, document upload validation, login status gating, and admin verification."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import re
import uuid
from typing import Any
from urllib.parse import urlparse

from flask import current_app
from sqlalchemy import func
from werkzeug.datastructures import FileStorage
from werkzeug.utils import secure_filename

from database import db
from database.models import (
    Address,
    FOOD_CATEGORIES,
    NGOVerificationAuditLog,
    NGOVerificationDocument,
    Notification,
    Organisation,
    STRICT_PASSWORD_ERROR_MSG,
    SUPPORTED_LANGUAGES,
    User,
    VERIFICATION_STATUSES,
    normalize_verification_status,
    utc_now,
    validate_strict_password,
)
from modules.address_service import LocationError, geocode_address_fields, get_primary_address, validate_postal_address
from modules.authentication import authenticate_user, serialize_user

VALID_NGO_TYPES = (
    "trust",
    "society",
    "section_8_company",
    "community_kitchen",
    "shelter",
    "charitable_foundation",
    "other",
)

ALLOWED_DOC_TYPES = (
    "registration_certificate",
    "tax_exemption_80g",
    "trust_deed",
    "pan_card",
    "address_proof",
    "other",
)

ALLOWED_MIME_BY_EXT = {
    "pdf": {"application/pdf", "application/x-pdf"},
    "png": {"image/png"},
    "jpg": {"image/jpeg", "image/pjpeg"},
    "jpeg": {"image/jpeg", "image/pjpeg"},
}

VERIFICATION_MESSAGES = {
    "PENDING_VERIFICATION": (
        "Thank you for submitting your NGO registration and supporting certificate(s). "
        "Your application is awaiting admin verification through manual review of your "
        "certificates, and your NGO will be officially registered under FoodoraX after the "
        "verification is completed."
    ),
    "UNDER_REVIEW": (
        "Your NGO verification certificates are currently being reviewed manually by our "
        "administration team. Your NGO will be officially registered under FoodoraX after "
        "the verification is completed."
    ),
    "REJECTED": "Your NGO application was rejected.",
    "SUSPENDED": (
        "Your NGO account has been suspended by an administrator and operational "
        "access is disabled."
    ),
}


class NGOVerificationError(Exception):
    """Domain error for NGO registration, document uploads, or verification workflow."""

    def __init__(self, message: str, status_code: int = 400, code: str = "ngo_verification_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _validate_website(raw_url: str | None) -> str | None:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise NGOVerificationError(
            "Official website must be a valid http:// or https:// URL.",
            status_code=422,
            code="invalid_website",
        )
    return cleaned


def _validate_and_store_document(
    file_storage: FileStorage,
    *,
    organisation_id: int,
    document_type: str = "registration_certificate",
) -> NGOVerificationDocument:
    """Validate file extension, MIME type, magic bytes, and size, then store safely outside static/."""
    if file_storage is None or not file_storage.filename:
        raise NGOVerificationError(
            "A supporting verification document is required.",
            status_code=422,
            code="missing_document",
        )

    doc_type = (document_type or "registration_certificate").strip().lower()
    if doc_type not in ALLOWED_DOC_TYPES:
        doc_type = "other"

    safe_original = secure_filename(file_storage.filename) or "document"
    if "." not in safe_original:
        raise NGOVerificationError(
            "Uploaded document must have a valid file extension (.pdf, .png, .jpg, .jpeg).",
            status_code=422,
            code="invalid_file_type",
        )
    ext = safe_original.rsplit(".", 1)[-1].lower()
    allowed_exts = set(current_app.config.get("ALLOWED_UPLOAD_EXTENSIONS", {"pdf", "png", "jpg", "jpeg"}))
    if ext not in allowed_exts:
        raise NGOVerificationError(
            f"Unsupported file type '.{ext}'. Allowed types: {', '.join(sorted(allowed_exts))}.",
            status_code=422,
            code="invalid_file_type",
        )

    stream = file_storage.stream
    stream.seek(0, 2)
    size_bytes = stream.tell()
    stream.seek(0)

    max_bytes = int(current_app.config.get("MAX_CONTENT_LENGTH", 5 * 1024 * 1024))
    if size_bytes <= 0:
        raise NGOVerificationError("Uploaded document cannot be empty.", 422, "empty_document")
    if size_bytes > max_bytes:
        raise NGOVerificationError(
            f"Document exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
            status_code=413,
            code="document_too_large",
        )

    header = stream.read(16)
    stream.seek(0)
    if ext == "pdf" and not header.startswith(b"%PDF"):
        raise NGOVerificationError("Uploaded PDF file is invalid or corrupted.", 422, "invalid_file_content")
    if ext == "png" and not header.startswith(b"\x89PNG\r\n\x1a\n"):
        raise NGOVerificationError("Uploaded PNG file is invalid or corrupted.", 422, "invalid_file_content")
    if ext in {"jpg", "jpeg"} and not header.startswith(b"\xff\xd8"):
        raise NGOVerificationError("Uploaded JPEG file is invalid or corrupted.", 422, "invalid_file_content")

    mime = (file_storage.mimetype or "").strip().lower()
    expected_mimes = ALLOWED_MIME_BY_EXT.get(ext, set())
    if mime and mime != "application/octet-stream" and mime not in expected_mimes:
        raise NGOVerificationError(
            f"File MIME type '{mime}' does not match '.{ext}'.",
            status_code=422,
            code="invalid_mime_type",
        )
    resolved_mime = mime if mime in expected_mimes else next(iter(expected_mimes), "application/octet-stream")

    upload_dir = Path(current_app.config["UPLOAD_FOLDER"])
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_filename = f"ngo_{organisation_id}_{uuid.uuid4().hex}.{ext}"
    target_path = (upload_dir / stored_filename).resolve()
    if upload_dir.resolve() not in target_path.parents:
        raise NGOVerificationError("Invalid storage path.", 400, "invalid_path")

    file_storage.save(str(target_path))

    return NGOVerificationDocument(
        organisation_id=organisation_id,
        document_type=doc_type,
        original_filename=safe_original[:255],
        stored_filename=stored_filename,
        mime_type=resolved_mime,
        file_size_bytes=size_bytes,
        review_status="PENDING_VERIFICATION",
    )


def _record_audit(
    *,
    organisation: Organisation,
    actor_user_id: int | None,
    action: str,
    previous_status: str | None,
    new_status: str,
    notes: str | None = None,
) -> NGOVerificationAuditLog:
    entry = NGOVerificationAuditLog(
        organisation_id=organisation.id,
        actor_user_id=actor_user_id,
        action=action,
        previous_status=previous_status,
        new_status=new_status,
        notes=(notes or "").strip() or None,
    )
    db.session.add(entry)
    return entry


def _notify_user(
    *,
    user_id: int,
    title: str,
    message: str,
    category: str = "verification",
    entity_type: str = "organisation",
    entity_id: int | None = None,
) -> None:
    db.session.add(
        Notification(
            user_id=user_id,
            title=title[:150],
            message=message,
            category=category,
            related_entity_type=entity_type,
            related_entity_id=entity_id,
        )
    )


def register_ngo_application(payload: dict, files: list[FileStorage] | None = None) -> tuple[User, Organisation]:
    """Register a new NGO with mandatory verification details, address, and document(s)."""
    if not isinstance(payload, dict):
        raise NGOVerificationError("Registration data is required.", 400)

    # Reject any attempt to self-assign verification status
    if payload.get("verification_status") not in (None, "", "PENDING_VERIFICATION", "pending"):
        raise NGOVerificationError(
            "NGOs cannot set or approve their own verification status.",
            status_code=403,
            code="verification_status_forbidden",
        )

    ngo_name = str(payload.get("organisation_name") or payload.get("name") or "").strip()
    reg_number = str(payload.get("registration_number") or "").strip()
    ngo_type = str(payload.get("ngo_type") or "trust").strip().lower()
    contact_name = str(payload.get("contact_name") or payload.get("full_name") or "").strip()
    email = str(payload.get("email") or payload.get("contact_email") or "").strip().lower()
    phone = str(payload.get("phone") or payload.get("contact_phone") or "").strip()
    password = str(payload.get("password") or "")
    description = str(payload.get("description") or "").strip()
    website = _validate_website(payload.get("website"))
    preferred_language = str(payload.get("preferred_language") or "en").strip().lower() or "en"

    missing = [
        label
        for label, value in (
            ("organisation_name", ngo_name),
            ("registration_number", reg_number),
            ("contact_name", contact_name),
            ("email", email),
            ("phone", phone),
            ("password", password),
            ("description", description),
        )
        if not value
    ]
    if missing:
        raise NGOVerificationError(
            f"Missing required NGO registration fields: {', '.join(missing)}.",
            status_code=422,
            code="missing_fields",
        )

    if ngo_type not in VALID_NGO_TYPES:
        raise NGOVerificationError(
            f"ngo_type must be one of {', '.join(VALID_NGO_TYPES)}.",
            status_code=422,
            code="invalid_ngo_type",
        )
    if preferred_language not in SUPPORTED_LANGUAGES:
        raise NGOVerificationError(
            f"preferred_language must be one of {', '.join(SUPPORTED_LANGUAGES)}.",
            status_code=422,
            code="invalid_language",
        )
    if len(re.findall(r"[A-Za-z0-9]", reg_number)) < 4:
        raise NGOVerificationError(
            "Registration number must contain at least 4 alphanumeric characters.",
            status_code=422,
            code="invalid_registration_number",
        )

    try:
        validate_strict_password(password)
    except ValueError as exc:
        raise NGOVerificationError(
            STRICT_PASSWORD_ERROR_MSG,
            status_code=400,
            code="weak_password",
        ) from exc

    if User.query.filter_by(email=email).first() is not None:
        raise NGOVerificationError(
            "An account with this email address already exists.",
            status_code=409,
            code="email_exists",
        )

    existing_reg = Organisation.query.filter(
        Organisation.org_type == "ngo",
        func.lower(Organisation.registration_number) == reg_number.lower(),
    ).first()
    if existing_reg is not None:
        raise NGOVerificationError(
            "An NGO with this registration number is already registered.",
            status_code=409,
            code="registration_number_exists",
        )

    # Validate postal address fields (never accept manual coordinates)
    addr_source = payload.get("address") if isinstance(payload.get("address"), dict) else {
        "building_or_org_name": payload.get("building_or_org_name") or ngo_name,
        "street_address": payload.get("street_address") or payload.get("address_line") or "",
        "area_locality": payload.get("area_locality") or payload.get("city") or "",
        "landmark": payload.get("landmark") or "",
        "city": payload.get("city") or "",
        "state": payload.get("state") or "",
        "pin_code": payload.get("pin_code") or "",
        "country": payload.get("country") or "India",
        **(
            {"latitude": payload["latitude"]}
            if "latitude" in payload
            else {}
        ),
        **(
            {"longitude": payload["longitude"]}
            if "longitude" in payload
            else {}
        ),
    }
    try:
        cleaned_addr = validate_postal_address(addr_source)
    except LocationError as err:
        raise NGOVerificationError(err.message, err.status_code, err.code) from err

    raw_capacity = payload.get("max_capacity_portions")
    max_capacity = None
    if raw_capacity not in (None, ""):
        try:
            max_capacity = int(raw_capacity)
        except (TypeError, ValueError) as exc:
            raise NGOVerificationError("max_capacity_portions must be a whole number.", 422) from exc
        if max_capacity <= 0:
            raise NGOVerificationError("max_capacity_portions must be greater than 0.", 422)

    raw_cats = payload.get("accepted_food_categories")
    accepted_categories: list[str] = []
    if isinstance(raw_cats, str) and raw_cats.strip():
        accepted_categories = [c.strip() for c in raw_cats.split(",") if c.strip()]
    elif isinstance(raw_cats, list):
        accepted_categories = [str(c).strip() for c in raw_cats if str(c).strip()]
    invalid_cats = [c for c in accepted_categories if c not in FOOD_CATEGORIES]
    if invalid_cats:
        raise NGOVerificationError(
            f"Unsupported food categories: {', '.join(invalid_cats)}.",
            status_code=422,
            code="invalid_food_category",
        )

    valid_files = [f for f in (files or []) if f is not None and f.filename]
    if not valid_files:
        raise NGOVerificationError(
            "Please upload at least one supporting NGO registration document (.pdf, .png, .jpg).",
            status_code=422,
            code="missing_document",
        )

    saved_paths: list[Path] = []
    try:
        user = User(
            full_name=contact_name,
            email=email,
            phone=phone,
            role="ngo",
            preferred_language=preferred_language,
        )
        user.set_password(password)
        db.session.add(user)
        db.session.flush()

        # Always assign PENDING_VERIFICATION regardless of registration number format.
        now = utc_now()
        org = Organisation(
            user_id=user.id,
            org_type="ngo",
            ngo_type=ngo_type,
            name=ngo_name,
            registration_number=reg_number,
            gov_reg_number=reg_number,
            website=website,
            description=description,
            contact_name=contact_name,
            contact_email=email,
            contact_phone=phone,
            max_capacity_portions=max_capacity,
            accepted_food_categories=accepted_categories,
            verification_status="PENDING_VERIFICATION",
            submitted_at=now,
            sla_deadline=now + timedelta(hours=2),
        )
        db.session.add(org)
        db.session.flush()

        addr = Address(
            organisation_id=org.id,
            building_or_org_name=str(cleaned_addr["building_or_org_name"]),
            street_address=str(cleaned_addr["street_address"]),
            area_locality=str(cleaned_addr["area_locality"]),
            landmark=cleaned_addr["landmark"],
            city=str(cleaned_addr["city"]),
            state=str(cleaned_addr["state"]),
            pin_code=str(cleaned_addr["pin_code"]),
            country=str(cleaned_addr["country"]),
            is_private=False,
        )
        geocode_res = geocode_address_fields(cleaned_addr)
        if geocode_res["status"] == "resolved":
            addr.set_internal_coordinates(
                latitude=geocode_res["latitude"],
                longitude=geocode_res["longitude"],
                provider=geocode_res["provider"],
                formatted_address=geocode_res.get("formatted_address"),
            )
        else:
            addr.geocoding_status = geocode_res["status"]
            addr.geocoding_provider = geocode_res.get("provider")
            addr.geocoded_at = utc_now()
        db.session.add(addr)

        doc_types = payload.get("document_types")
        for idx, file_item in enumerate(valid_files):
            dtype = "registration_certificate"
            if isinstance(doc_types, list) and idx < len(doc_types) and doc_types[idx]:
                dtype = str(doc_types[idx])
            elif idx > 0:
                dtype = "other"
            doc = _validate_and_store_document(file_item, organisation_id=org.id, document_type=dtype)
            if idx == 0:
                org.certificate_file = doc.stored_filename
            db.session.add(doc)
            saved_paths.append(Path(current_app.config["UPLOAD_FOLDER"]) / doc.stored_filename)

        _record_audit(
            organisation=org,
            actor_user_id=user.id,
            action="submitted",
            previous_status=None,
            new_status="PENDING_VERIFICATION",
            notes="Initial NGO application and verification document(s) submitted.",
        )
        _notify_user(
            user_id=user.id,
            title="NGO Registration Received",
            message=VERIFICATION_MESSAGES["PENDING_VERIFICATION"],
            entity_id=org.id,
        )

        db.session.commit()
        return user, org
    except NGOVerificationError:
        db.session.rollback()
        for path in saved_paths:
            path.unlink(missing_ok=True)
        raise
    except ValueError as exc:
        db.session.rollback()
        for path in saved_paths:
            path.unlink(missing_ok=True)
        raise NGOVerificationError(str(exc), 422, "validation_error") from exc
    except Exception as exc:
        db.session.rollback()
        for path in saved_paths:
            path.unlink(missing_ok=True)
        raise NGOVerificationError("Unable to complete NGO registration.", 500) from exc


def get_ngo_login_status_error(org: Organisation | None) -> tuple[str, str] | None:
    """Return (error_code, user_facing_message) if NGO is not VERIFIED."""
    if org is None:
        return "ngo_profile_missing", "NGO organisation profile is missing."
    status = org.verification_status
    if status == "VERIFIED":
        if not org.is_active:
            return "ngo_suspended", VERIFICATION_MESSAGES["SUSPENDED"]
        return None
    if status == "PENDING_VERIFICATION":
        return "ngo_pending_verification", VERIFICATION_MESSAGES["PENDING_VERIFICATION"]
    if status == "UNDER_REVIEW":
        return "ngo_under_review", VERIFICATION_MESSAGES["UNDER_REVIEW"]
    if status == "REJECTED":
        reason = f" Reason: {org.verification_notes}." if org.verification_notes else ""
        return (
            "ngo_rejected",
            f"Your NGO application was rejected.{reason} Please sign in on the web portal or submit corrected verification documents.",
        )
    if status == "SUSPENDED":
        reason = f" Reason: {org.verification_notes}." if org.verification_notes else ""
        return "ngo_suspended", f"{VERIFICATION_MESSAGES['SUSPENDED']}{reason}"
    return "ngo_not_verified", VERIFICATION_MESSAGES["PENDING_VERIFICATION"]


def authenticate_ngo_for_api(email: str, password: str) -> tuple[User, Organisation]:
    """Authenticate an NGO user and enforce VERIFIED status before granting API session."""
    user = authenticate_user(email=email, password=password)
    if user.role != "ngo":
        raise NGOVerificationError(
            "This endpoint is reserved for NGO accounts.",
            status_code=403,
            code="ngo_role_required",
        )
    org = user.organisation
    status_issue = get_ngo_login_status_error(org)
    if status_issue is not None:
        code, message = status_issue
        raise NGOVerificationError(message, status_code=403, code=code)
    return user, org


def require_verified_ngo(user) -> Organisation:
    """Backend guard ensuring only VERIFIED, active NGOs can access operational NGO features."""
    if not getattr(user, "is_authenticated", False) or user.role != "ngo":
        raise NGOVerificationError("NGO authentication is required.", 403, "forbidden")
    org = getattr(user, "organisation", None)
    status_issue = get_ngo_login_status_error(org)
    if status_issue is not None:
        code, message = status_issue
        raise NGOVerificationError(message, status_code=403, code=code)
    return org


def submit_corrected_documents(
    user: User, files: list[FileStorage], notes: str | None = None, document_type: str = "other"
) -> list[NGOVerificationDocument]:
    """Allow a non-suspended NGO to upload corrected/additional verification documents."""
    if user.role != "ngo" or user.organisation is None:
        raise NGOVerificationError("Only NGO accounts can submit verification documents.", 403)
    org = user.organisation
    if org.verification_status == "SUSPENDED":
        raise NGOVerificationError(
            "Suspended NGOs cannot resubmit documents; contact an administrator.",
            status_code=403,
            code="ngo_suspended",
        )
    valid_files = [f for f in (files or []) if f is not None and f.filename]
    if not valid_files:
        raise NGOVerificationError("Select at least one document to upload.", 422, "missing_document")

    created_docs: list[NGOVerificationDocument] = []
    saved_paths: list[Path] = []
    try:
        for file_item in valid_files:
            doc = _validate_and_store_document(
                file_item, organisation_id=org.id, document_type=document_type
            )
            db.session.add(doc)
            created_docs.append(doc)
            saved_paths.append(Path(current_app.config["UPLOAD_FOLDER"]) / doc.stored_filename)

        prev = org.verification_status
        if prev == "REJECTED":
            org.verification_status = "PENDING_VERIFICATION"
        _record_audit(
            organisation=org,
            actor_user_id=user.id,
            action="resubmitted_documents",
            previous_status=prev,
            new_status=org.verification_status,
            notes=notes or "Additional verification document uploaded by NGO.",
        )
        db.session.commit()
        return created_docs
    except NGOVerificationError:
        db.session.rollback()
        for path in saved_paths:
            path.unlink(missing_ok=True)
        raise


def serialize_ngo_application(org: Organisation, *, include_audit: bool = False) -> dict[str, Any]:
    """Serialize an NGO organisation, address, and document metadata safely."""
    addr = get_primary_address(org.id)
    docs = [
        {
            "id": d.id,
            "document_type": d.document_type,
            "original_filename": d.original_filename,
            "mime_type": d.mime_type,
            "file_size_bytes": d.file_size_bytes,
            "review_status": d.review_status,
            "admin_notes": d.admin_notes,
            "uploaded_at": d.uploaded_at.isoformat() if d.uploaded_at else None,
            "reviewed_at": d.reviewed_at.isoformat() if d.reviewed_at else None,
        }
        for d in sorted(org.verification_documents, key=lambda x: x.uploaded_at or utc_now(), reverse=True)
    ]
    data = {
        "id": org.id,
        "user_id": org.user_id,
        "name": org.name,
        "ngo_type": org.ngo_type,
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
        "verified_by_admin_id": org.verified_by_admin_id,
        "verified_at": org.verified_at.isoformat() if org.verified_at else None,
        "is_active": org.is_active,
        "is_available": org.is_available,
        "is_eligible_for_matching": org.is_eligible_for_matching,
        "created_at": org.created_at.isoformat() if org.created_at else None,
        "address": addr.to_dict(include_private=True) if addr else None,
        "documents": docs,
    }
    if include_audit:
        data["audit_history"] = [
            {
                "id": log.id,
                "action": log.action,
                "previous_status": log.previous_status,
                "new_status": log.new_status,
                "notes": log.notes,
                "actor_user_id": log.actor_user_id,
                "created_at": log.created_at.isoformat() if log.created_at else None,
            }
            for log in org.verification_audit_logs
        ]
    return data


def list_ngo_applications(status_filter: str | None = None) -> list[Organisation]:
    """List NGO applications for administrators, optionally filtered by verification status."""
    query = Organisation.query.filter_by(org_type="ngo")
    if status_filter:
        try:
            normalized = normalize_verification_status(status_filter)
        except ValueError as exc:
            raise NGOVerificationError(
                f"Invalid status filter. Allowed: {', '.join(VERIFICATION_STATUSES)}.",
                status_code=400,
                code="invalid_status_filter",
            ) from exc
        query = query.filter_by(verification_status=normalized)
    return query.order_by(Organisation.created_at.desc()).all()


def get_ngo_application(ngo_org_id: int) -> Organisation:
    """Fetch an NGO organisation record or raise 404."""
    org = db.session.get(Organisation, ngo_org_id)
    if org is None or org.org_type != "ngo":
        raise NGOVerificationError("NGO application not found.", 404, "not_found")
    return org


def admin_decide_ngo(
    *,
    admin_user: User,
    ngo_org_id: int,
    decision: str,
    notes: str | None = None,
) -> Organisation:
    """Admin-only transactional state change for an NGO application."""
    if not getattr(admin_user, "is_authenticated", False) or admin_user.role != "admin":
        raise NGOVerificationError("Administrator privileges required.", 403, "forbidden")

    org = get_ngo_application(ngo_org_id)
    action = (decision or "").strip().lower()
    cleaned_notes = (notes or "").strip() or None
    prev_status = org.verification_status
    now = utc_now()

    action_map = {
        "under_review": ("UNDER_REVIEW", "under_review", "NGO Application Under Review"),
        "request_documents": (
            "UNDER_REVIEW",
            "requested_documents",
            "Additional NGO Documents Requested",
        ),
        "approve": ("VERIFIED", "verified", "NGO Application Verified"),
        "verify": ("VERIFIED", "verified", "NGO Application Verified"),
        "reject": ("REJECTED", "rejected", "NGO Application Rejected"),
        "suspend": ("SUSPENDED", "suspended", "NGO Account Suspended"),
    }
    if action not in action_map:
        raise NGOVerificationError(
            "Decision must be one of: under_review, request_documents, approve, reject, suspend.",
            status_code=400,
            code="invalid_decision",
        )

    new_status, audit_action, notif_title = action_map[action]
    if action in {"reject", "suspend", "request_documents"} and not cleaned_notes:
        raise NGOVerificationError(
            f"A reason/note is required when performing '{action}'.",
            status_code=422,
            code="reason_required",
        )

    org.verification_status = new_status
    org.verification_notes = cleaned_notes
    org.verified_by_admin_id = admin_user.id
    org.verified_at = now
    org.is_active = new_status != "SUSPENDED"

    # Update uploaded documents' review state consistently
    for doc in org.verification_documents:
        doc.review_status = new_status
        doc.admin_notes = cleaned_notes
        doc.reviewed_by_admin_id = admin_user.id
        doc.reviewed_at = now

    _record_audit(
        organisation=org,
        actor_user_id=admin_user.id,
        action=audit_action,
        previous_status=prev_status,
        new_status=new_status,
        notes=cleaned_notes or f"Decision '{new_status}' recorded by administrator.",
    )

    if new_status == "VERIFIED":
        notif_msg = "Your NGO has been verified by an administrator. You may now access FoodoraX matching and collection features."
    elif new_status == "UNDER_REVIEW":
        notif_msg = f"Your NGO verification status is UNDER_REVIEW. {cleaned_notes or ''}".strip()
    elif new_status == "REJECTED":
        notif_msg = f"Your NGO application was rejected. Reason: {cleaned_notes}"
    else:
        notif_msg = f"Your NGO account was suspended. Reason: {cleaned_notes}"

    _notify_user(
        user_id=org.user_id,
        title=notif_title,
        message=notif_msg,
        entity_id=org.id,
    )
    db.session.commit()
    return org


def get_ngo_document_path(ngo_org_id: int, doc_id: int) -> tuple[NGOVerificationDocument, Path]:
    """Locate a stored NGO verification document securely inside UPLOAD_FOLDER."""
    doc = db.session.get(NGOVerificationDocument, doc_id)
    if doc is None or doc.organisation_id != ngo_org_id:
        raise NGOVerificationError("Verification document not found.", 404, "document_not_found")
    upload_dir = Path(current_app.config["UPLOAD_FOLDER"]).resolve()
    file_path = (upload_dir / doc.stored_filename).resolve()
    if upload_dir not in file_path.parents or not file_path.is_file():
        raise NGOVerificationError("Stored document file could not be found.", 404, "file_missing")
    return doc, file_path
