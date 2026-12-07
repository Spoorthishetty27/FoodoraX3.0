"""SQLAlchemy ORM models for all 10 FoodoraX tables."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import re
from flask_login import UserMixin
from werkzeug.security import check_password_hash, generate_password_hash
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.orm import validates

from database.database import db


def utc_now() -> datetime:
    """Return a timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize SQLite naive datetimes back to UTC-aware datetimes."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# Shared domain constants (kept consistent across models, APIs & frontend)
# ---------------------------------------------------------------------------

USER_ROLES = ("donor", "ngo", "admin")
ORGANISATION_TYPES = ("donor", "ngo")
SUPPORTED_LANGUAGES = ("en", "hi", "kn")

STRICT_PASSWORD_ERROR_MSG = (
    "Password must be 8-15 characters long and contain at least one uppercase letter, "
    "one number, and one special character."
)
STRICT_PASSWORD_SPECIAL_CHARS = r"!@#$%^&*()_+\-=\[\]{}|;:,.<>?"
STRICT_PASSWORD_PATTERN = re.compile(
    rf"^(?=.*[A-Z])(?=.*\d)(?=.*[{STRICT_PASSWORD_SPECIAL_CHARS}])"
    rf"[A-Za-z\d{STRICT_PASSWORD_SPECIAL_CHARS}]{{8,15}}$"
)


def validate_strict_password(raw_password: str) -> str:
    """Enforce strict password complexity rules across all registration paths."""
    pw = raw_password or ""
    if (
        not (8 <= len(pw) <= 15)
        or not any(c.isupper() for c in pw)
        or not any(c.isdigit() for c in pw)
        or not re.search(rf"[{STRICT_PASSWORD_SPECIAL_CHARS}]", pw)
        or not STRICT_PASSWORD_PATTERN.match(pw)
    ):
        raise ValueError(STRICT_PASSWORD_ERROR_MSG)
    return pw

VERIFICATION_STATUSES = (
    "PENDING_VERIFICATION",
    "UNDER_REVIEW",
    "VERIFIED",
    "REJECTED",
    "SUSPENDED",
)

_LEGACY_VERIFICATION_ALIASES = {
    "PENDING": "PENDING_VERIFICATION",
    "PENDING_VERIFICATION": "PENDING_VERIFICATION",
    "UNDER_REVIEW": "UNDER_REVIEW",
    "CORRECTIONS_REQUESTED": "UNDER_REVIEW",
    "APPROVED": "VERIFIED",
    "VERIFIED": "VERIFIED",
    "REJECTED": "REJECTED",
    "SUSPENDED": "SUSPENDED",
}


def normalize_verification_status(value: str | None) -> str:
    """Normalize verification status strings (including legacy aliases) safely."""
    key = (value or "").strip().upper()
    if key in _LEGACY_VERIFICATION_ALIASES:
        return _LEGACY_VERIFICATION_ALIASES[key]
    raise ValueError(f"verification_status must be one of {VERIFICATION_STATUSES}.")

GEOCODING_STATUSES = ("pending", "resolved", "ambiguous", "failed")

FOOD_CATEGORIES = (
    "prepared_meal",
    "cooked_staples",
    "bakery",
    "fresh_produce",
    "dairy",
    "packaged",
    "beverages",
    "other",
)

QUANTITY_UNITS = ("portions", "kg", "litres", "boxes", "packets", "trays")

DONATION_STATUSES = (
    "Available",
    "Matched",
    "Accepted",
    "Collected",
    "Distributed",
    "Completed",
    "Expired",
    "Cancelled",
    "Collection Failed",
)

VALID_DONATION_TRANSITIONS: dict[str, set[str]] = {
    "Available": {"Matched", "Accepted", "Expired", "Cancelled"},
    "Matched": {"Accepted", "Available", "Expired", "Cancelled"},
    "Accepted": {"Collected", "Collection Failed", "Cancelled", "Expired"},
    "Collected": {"Distributed", "Collection Failed"},
    "Distributed": {"Completed"},
    "Completed": set(),
    "Expired": set(),
    "Cancelled": set(),
    "Collection Failed": {"Available", "Matched", "Cancelled", "Expired"},
}

MATCH_STATUSES = ("Recommended", "Accepted", "Rejected", "Superseded", "Expired")

COLLECTION_STATUSES = (
    "Scheduled",
    "OTP_Pending",
    "Collected",
    "Distributed",
    "Completed",
    "Failed",
    "Cancelled",
)

VOICE_CHANNELS = ("web_mic", "web_text", "phone_call")
VOICE_SESSION_STATUSES = ("active", "awaiting_confirmation", "confirmed", "abandoned")
CREATION_CHANNELS = ("web_form", "web_voice", "phone_call")


# ---------------------------------------------------------------------------
# 1. Users
# ---------------------------------------------------------------------------

class User(db.Model, UserMixin):
    """Platform user account (donor, NGO representative, or admin)."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('donor', 'ngo', 'admin')",
            name="valid_user_role",
        ),
        CheckConstraint(
            "preferred_language IN ('en', 'hi', 'kn')",
            name="valid_user_language",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(20), nullable=True)
    is_phone_verified = db.Column(db.Boolean, nullable=False, default=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    preferred_language = db.Column(db.String(10), nullable=False, default="en")
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    organisation = db.relationship(
        "Organisation",
        back_populates="user",
        uselist=False,
        foreign_keys="Organisation.user_id",
        cascade="all, delete-orphan",
    )
    notifications = db.relationship(
        "Notification",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    voice_sessions = db.relationship(
        "VoiceSession",
        back_populates="user",
    )

    @validates("full_name")
    def _validate_full_name(self, _key: str, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError("Full name is required.")
        return cleaned

    @validates("email")
    def _validate_email(self, _key: str, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if "@" not in cleaned or "." not in cleaned.split("@")[-1]:
            raise ValueError("A valid email address is required.")
        return cleaned

    @validates("role")
    def _validate_role(self, _key: str, value: str) -> str:
        if value not in USER_ROLES:
            raise ValueError(f"Role must be one of {USER_ROLES}.")
        return value

    @validates("preferred_language")
    def _validate_language(self, _key: str, value: str) -> str:
        if value not in SUPPORTED_LANGUAGES:
            raise ValueError(f"Language must be one of {SUPPORTED_LANGUAGES}.")
        return value

    def set_password(self, raw_password: str) -> None:
        """Validate strict password complexity, hash, and store; never store plain text."""
        validate_strict_password(raw_password)
        self.password_hash = generate_password_hash(raw_password)

    def check_password(self, raw_password: str) -> bool:
        """Verify a candidate password against the stored password hash."""
        if not raw_password or not self.password_hash:
            return False
        return check_password_hash(self.password_hash, raw_password)

    @property
    def name(self) -> str:
        """Alias for full_name used by admin/onboarding views."""
        return self.full_name

    @property
    def phone_number(self) -> str | None:
        """Alias for phone column."""
        return self.phone

    def __repr__(self) -> str:
        return f"<User id={self.id} email={self.email!r} role={self.role!r}>"


# ---------------------------------------------------------------------------
# 2. Organisations
# ---------------------------------------------------------------------------

class Organisation(db.Model):
    """Donor or NGO organisation profile and verification status."""

    __tablename__ = "organisations"
    __table_args__ = (
        CheckConstraint(
            "org_type IN ('donor', 'ngo')",
            name="valid_org_type",
        ),
        CheckConstraint(
            "verification_status IN ('PENDING_VERIFICATION', 'UNDER_REVIEW', 'VERIFIED', 'REJECTED', 'SUSPENDED')",
            name="valid_verification_status",
        ),
        CheckConstraint(
            "max_capacity_portions IS NULL OR max_capacity_portions > 0",
            name="positive_max_capacity",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    org_type = db.Column(db.String(20), nullable=False, index=True)
    ngo_type = db.Column(db.String(60), nullable=True)
    name = db.Column(db.String(200), nullable=False)
    donor_category = db.Column(db.String(50), nullable=True)
    registration_number = db.Column(db.String(100), nullable=True)
    website = db.Column(db.String(255), nullable=True)
    description = db.Column(db.Text, nullable=True)
    contact_name = db.Column(db.String(120), nullable=False)
    contact_email = db.Column(db.String(255), nullable=False)
    contact_phone = db.Column(db.String(20), nullable=False)

    # NGO collection capacity & accepted categories
    max_capacity_portions = db.Column(db.Integer, nullable=True)
    accepted_food_categories = db.Column(db.JSON, nullable=False, default=list)

    # Verification, Express 2-Hour SLA & availability
    certificate_file = db.Column(db.String(255), nullable=True)
    gov_reg_number = db.Column(db.String(100), nullable=True)
    verification_status = db.Column(
        db.String(30), nullable=False, default="PENDING_VERIFICATION", index=True
    )
    verification_notes = db.Column(db.Text, nullable=True)
    verified_by_admin_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    submitted_at = db.Column(db.DateTime(timezone=True), nullable=True, default=utc_now)
    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    sla_deadline = db.Column(db.DateTime(timezone=True), nullable=True)
    is_available = db.Column(db.Boolean, nullable=False, default=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    user = db.relationship("User", back_populates="organisation", foreign_keys=[user_id])
    verified_by_admin = db.relationship("User", foreign_keys=[verified_by_admin_id])
    addresses = db.relationship(
        "Address", back_populates="organisation", cascade="all, delete-orphan"
    )
    verification_documents = db.relationship(
        "NGOVerificationDocument",
        back_populates="organisation",
        cascade="all, delete-orphan",
    )
    verification_audit_logs = db.relationship(
        "NGOVerificationAuditLog",
        back_populates="organisation",
        cascade="all, delete-orphan",
        order_by="NGOVerificationAuditLog.created_at.desc()",
    )
    donations = db.relationship(
        "Donation",
        back_populates="donor_organisation",
        foreign_keys="Donation.donor_org_id",
    )
    matches = db.relationship(
        "Match",
        back_populates="ngo_organisation",
        foreign_keys="Match.ngo_org_id",
    )
    collections = db.relationship(
        "Collection",
        back_populates="ngo_organisation",
        foreign_keys="Collection.ngo_org_id",
    )

    @validates("org_type")
    def _validate_org_type(self, _key: str, value: str) -> str:
        if value not in ORGANISATION_TYPES:
            raise ValueError(f"org_type must be one of {ORGANISATION_TYPES}.")
        return value

    @validates("name", "contact_name", "contact_email", "contact_phone")
    def _validate_required_strings(self, key: str, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"{key} is required.")
        return cleaned

    @validates("verification_status")
    def _validate_verification_status(self, _key: str, value: str) -> str:
        return normalize_verification_status(value)

    @validates("max_capacity_portions")
    def _validate_capacity(self, _key: str, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("max_capacity_portions must be greater than 0.")
        return value

    @property
    def is_eligible_for_matching(self) -> bool:
        """Only verified, active, and available NGOs may receive donation matches."""
        return (
            self.org_type == "ngo"
            and self.verification_status == "VERIFIED"
            and self.is_active is True
            and self.is_available is True
        )

    @classmethod
    def eligible_ngos_query(cls):
        """Return a SQLAlchemy query restricted strictly to verified, active NGOs."""
        return cls.query.filter_by(
            org_type="ngo",
            verification_status="VERIFIED",
            is_active=True,
            is_available=True,
        )

    def __repr__(self) -> str:
        return (
            f"<Organisation id={self.id} name={self.name!r} "
            f"type={self.org_type!r} status={self.verification_status!r}>"
        )


# ---------------------------------------------------------------------------
# 3. Addresses (Postal Input -> Internal Geocoded Coordinates)
# ---------------------------------------------------------------------------

class Address(db.Model):
    """Postal address with internally geocoded latitude and longitude."""

    __tablename__ = "addresses"
    __table_args__ = (
        CheckConstraint(
            "geocoding_status IN ('pending', 'resolved', 'ambiguous', 'failed')",
            name="valid_geocoding_status",
        ),
        CheckConstraint(
            "latitude IS NULL OR (latitude >= -90.0 AND latitude <= 90.0)",
            name="valid_latitude_range",
        ),
        CheckConstraint(
            "longitude IS NULL OR (longitude >= -180.0 AND longitude <= 180.0)",
            name="valid_longitude_range",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=True, index=True
    )

    # User-supplied postal fields (never raw lat/lon from users)
    building_or_org_name = db.Column(db.String(200), nullable=False)
    street_address = db.Column(db.String(255), nullable=False)
    area_locality = db.Column(db.String(150), nullable=False)
    landmark = db.Column(db.String(150), nullable=True)
    city = db.Column(db.String(100), nullable=False, index=True)
    state = db.Column(db.String(100), nullable=False)
    pin_code = db.Column(db.String(12), nullable=False, index=True)
    country = db.Column(db.String(80), nullable=False, default="India")

    # Internally populated geocoding fields
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    geocoding_status = db.Column(db.String(20), nullable=False, default="pending")
    geocoding_provider = db.Column(db.String(50), nullable=True)
    formatted_address = db.Column(db.String(500), nullable=True)
    geocoded_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Privacy flag: private donor addresses must not be exposed publicly
    is_private = db.Column(db.Boolean, nullable=False, default=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    organisation = db.relationship("Organisation", back_populates="addresses")
    donations = db.relationship("Donation", back_populates="pickup_address")

    @validates(
        "building_or_org_name",
        "street_address",
        "area_locality",
        "city",
        "state",
        "pin_code",
        "country",
    )
    def _validate_postal_required(self, key: str, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"Address field '{key}' is required.")
        return cleaned

    @validates("geocoding_status")
    def _validate_geocoding_status(self, _key: str, value: str) -> str:
        if value not in GEOCODING_STATUSES:
            raise ValueError(f"geocoding_status must be one of {GEOCODING_STATUSES}.")
        return value

    def to_geocoding_query(self) -> str:
        """Assemble a clean postal query string for the backend geocoding service."""
        parts = [
            self.building_or_org_name,
            self.street_address,
            self.area_locality,
            self.city,
            self.state,
            self.pin_code,
            self.country or "India",
        ]
        return ", ".join(part for part in parts if part)

    def set_internal_coordinates(
        self,
        latitude: float,
        longitude: float,
        provider: str,
        formatted_address: str | None = None,
    ) -> None:
        """Store coordinates produced internally by the backend geocoder."""
        if not (-90.0 <= latitude <= 90.0) or not (-180.0 <= longitude <= 180.0):
            raise ValueError("Coordinates out of valid geographic bounds.")
        self.latitude = float(latitude)
        self.longitude = float(longitude)
        self.geocoding_provider = provider
        self.geocoding_status = "resolved"
        self.geocoded_at = utc_now()
        if formatted_address:
            self.formatted_address = formatted_address

    def to_dict(self, include_private: bool = False) -> dict:
        """Serialize address while protecting private donor street details."""
        data = {
            "id": self.id,
            "area_locality": self.area_locality,
            "city": self.city,
            "state": self.state,
            "pin_code": self.pin_code,
            "country": self.country or "India",
            "geocoding_status": self.geocoding_status,
            "geocoded_at": self.geocoded_at.isoformat() if self.geocoded_at else None,
        }
        if include_private or not self.is_private:
            data.update(
                {
                    "building_or_org_name": self.building_or_org_name,
                    "street_address": self.street_address,
                    "landmark": self.landmark,
                    "latitude": self.latitude,
                    "longitude": self.longitude,
                    "formatted_address": self.formatted_address,
                }
            )
        return data

    def __repr__(self) -> str:
        return f"<Address id={self.id} area={self.area_locality!r} city={self.city!r}>"


# ---------------------------------------------------------------------------
# 4. Donations
# ---------------------------------------------------------------------------

class Donation(db.Model):
    """Surplus food donation created via web form, web voice, or phone call."""

    __tablename__ = "donations"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="positive_donation_quantity"),
        CheckConstraint(
            "status IN ('Available', 'Matched', 'Accepted', 'Collected', "
            "'Distributed', 'Completed', 'Expired', 'Cancelled', 'Collection Failed')",
            name="valid_donation_status",
        ),
        CheckConstraint(
            "created_via IN ('web_form', 'web_voice', 'phone_call')",
            name="valid_donation_channel",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    donor_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    pickup_address_id = db.Column(
        db.Integer, db.ForeignKey("addresses.id", ondelete="RESTRICT"), nullable=False
    )

    food_name = db.Column(db.String(200), nullable=False)
    food_category = db.Column(db.String(50), nullable=False, index=True)
    description = db.Column(db.Text, nullable=True)
    quantity = db.Column(db.Float, nullable=False)
    quantity_unit = db.Column(db.String(30), nullable=False)

    # Partial meal allocation fields
    total_meals = db.Column(db.Integer, nullable=True)
    remaining_meals = db.Column(db.Integer, nullable=True)
    meal_claim_status = db.Column(
        db.String(30), nullable=False, default="available", index=True
    )

    # Food information & safety metadata (AI never certifies safety)
    prepared_at = db.Column(db.DateTime(timezone=True), nullable=True)
    storage_conditions = db.Column(db.String(100), nullable=True)
    allergen_info = db.Column(db.String(255), nullable=True)
    packaging_info = db.Column(db.String(255), nullable=True)
    pickup_deadline = db.Column(db.DateTime(timezone=True), nullable=False, index=True)
    additional_instructions = db.Column(db.Text, nullable=True)

    # Map pickup location snapshot (validated server-side)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    formatted_address = db.Column(db.Text, nullable=True)
    pincode = db.Column(db.String(12), nullable=True, index=True)
    landmark_notes = db.Column(db.String(255), nullable=True)
    location_accuracy_meters = db.Column(db.Float, nullable=True)

    contact_name = db.Column(db.String(120), nullable=False)
    contact_phone = db.Column(db.String(20), nullable=False)

    status = db.Column(db.String(30), nullable=False, default="Available", index=True)
    needs_human_review = db.Column(db.Boolean, nullable=False, default=False)
    safety_warnings_json = db.Column(db.JSON, nullable=False, default=list)
    created_via = db.Column(db.String(20), nullable=False, default="web_form")

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    donor_organisation = db.relationship(
        "Organisation", back_populates="donations", foreign_keys=[donor_org_id]
    )
    pickup_address = db.relationship("Address", back_populates="donations")
    matches = db.relationship(
        "Match", back_populates="donation", cascade="all, delete-orphan"
    )
    meal_claims = db.relationship(
        "MealClaim", back_populates="donation", cascade="all, delete-orphan"
    )
    collection = db.relationship(
        "Collection",
        back_populates="donation",
        uselist=False,
        cascade="all, delete-orphan",
    )
    impact_record = db.relationship(
        "ImpactRecord",
        back_populates="donation",
        uselist=False,
        cascade="all, delete-orphan",
    )
    voice_session = db.relationship(
        "VoiceSession",
        back_populates="donation",
        uselist=False,
    )

    @validates("food_name", "contact_name", "contact_phone")
    def _validate_required_text(self, key: str, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"Donation field '{key}' is required.")
        return cleaned

    @validates("quantity")
    def _validate_quantity(self, _key: str, value: float) -> float:
        if value is None or float(value) <= 0:
            raise ValueError("Donation quantity must be greater than 0.")
        return float(value)

    @validates("quantity_unit")
    def _validate_quantity_unit(self, _key: str, value: str) -> str:
        if value not in QUANTITY_UNITS:
            raise ValueError(f"quantity_unit must be one of {QUANTITY_UNITS}.")
        return value

    @validates("food_category")
    def _validate_food_category(self, _key: str, value: str) -> str:
        if value not in FOOD_CATEGORIES:
            raise ValueError(f"food_category must be one of {FOOD_CATEGORIES}.")
        return value

    @validates("status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in DONATION_STATUSES:
            raise ValueError(f"Donation status must be one of {DONATION_STATUSES}.")
        return value

    @validates("created_via")
    def _validate_channel(self, _key: str, value: str) -> str:
        if value not in CREATION_CHANNELS:
            raise ValueError(f"created_via must be one of {CREATION_CHANNELS}.")
        return value

    def transition_to(self, new_status: str) -> None:
        """Enforce valid lifecycle transitions for a donation."""
        if new_status not in DONATION_STATUSES:
            raise ValueError(f"Unknown donation status: {new_status}")
        allowed = VALID_DONATION_TRANSITIONS.get(self.status, set())
        if new_status not in allowed:
            raise ValueError(
                f"Invalid status transition from '{self.status}' to '{new_status}'."
            )
        self.status = new_status

    @property
    def prepared_time(self) -> datetime | None:
        """Alias for prepared_at supporting prepared_time naming across API & UI."""
        return self.prepared_at

    @prepared_time.setter
    def prepared_time(self, value: datetime | None) -> None:
        self.prepared_at = value

    def __repr__(self) -> str:
        return (
            f"<Donation id={self.id} food={self.food_name!r} "
            f"qty={self.quantity} {self.quantity_unit} status={self.status!r}>"
        )


# ---------------------------------------------------------------------------
# 5. NGO Verification Documents
# ---------------------------------------------------------------------------

class NGOVerificationDocument(db.Model):
    """Restricted verification files uploaded by NGOs for admin review."""

    __tablename__ = "ngo_verification_documents"
    __table_args__ = (
        CheckConstraint("file_size_bytes > 0", name="positive_file_size"),
        CheckConstraint(
            "review_status IN ('PENDING_VERIFICATION', 'UNDER_REVIEW', 'VERIFIED', 'REJECTED', 'SUSPENDED')",
            name="valid_doc_review_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_type = db.Column(db.String(60), nullable=False)
    original_filename = db.Column(db.String(255), nullable=False)
    stored_filename = db.Column(db.String(255), unique=True, nullable=False)
    mime_type = db.Column(db.String(100), nullable=False)
    file_size_bytes = db.Column(db.Integer, nullable=False)
    review_status = db.Column(db.String(30), nullable=False, default="PENDING_VERIFICATION")
    admin_notes = db.Column(db.Text, nullable=True)
    reviewed_by_admin_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    uploaded_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    reviewed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Relationships
    organisation = db.relationship("Organisation", back_populates="verification_documents")
    reviewed_by_admin = db.relationship("User", foreign_keys=[reviewed_by_admin_id])

    @validates("review_status")
    def _validate_review_status(self, _key: str, value: str) -> str:
        return normalize_verification_status(value)

    def __repr__(self) -> str:
        return (
            f"<NGOVerificationDocument id={self.id} org_id={self.organisation_id} "
            f"status={self.review_status!r}>"
        )


class NGOVerificationAuditLog(db.Model):
    """Immutable audit trail of NGO verification submissions and admin decisions."""

    __tablename__ = "ngo_verification_audit_logs"

    id = db.Column(db.Integer, primary_key=True)
    organisation_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action = db.Column(db.String(50), nullable=False)
    previous_status = db.Column(db.String(30), nullable=True)
    new_status = db.Column(db.String(30), nullable=False)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    organisation = db.relationship("Organisation", back_populates="verification_audit_logs")
    actor_user = db.relationship("User", foreign_keys=[actor_user_id])

    def __repr__(self) -> str:
        return (
            f"<NGOVerificationAuditLog id={self.id} org_id={self.organisation_id} "
            f"action={self.action!r} new_status={self.new_status!r}>"
        )


# ---------------------------------------------------------------------------
# 6. Matches
# ---------------------------------------------------------------------------

class Match(db.Model):
    """Ranked NGO recommendation generated by the deterministic matching engine."""

    __tablename__ = "matches"
    __table_args__ = (
        UniqueConstraint("donation_id", "ngo_org_id", name="uq_matches_donation_ngo"),
        CheckConstraint("score >= 0.0 AND score <= 100.0", name="valid_match_score"),
        CheckConstraint(
            "status IN ('Recommended', 'Accepted', 'Rejected', 'Superseded', 'Expired')",
            name="valid_match_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    donation_id = db.Column(
        db.Integer, db.ForeignKey("donations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ngo_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    score = db.Column(db.Float, nullable=False)
    distance_km = db.Column(db.Float, nullable=True)
    explanation_json = db.Column(db.JSON, nullable=False, default=dict)
    rank_order = db.Column(db.Integer, nullable=False, default=1)
    status = db.Column(db.String(20), nullable=False, default="Recommended", index=True)
    rejection_reason = db.Column(db.String(255), nullable=True)
    responded_at = db.Column(db.DateTime(timezone=True), nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    # Relationships
    donation = db.relationship("Donation", back_populates="matches")
    ngo_organisation = db.relationship(
        "Organisation", back_populates="matches", foreign_keys=[ngo_org_id]
    )
    collection = db.relationship("Collection", back_populates="match", uselist=False)

    @validates("status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in MATCH_STATUSES:
            raise ValueError(f"Match status must be one of {MATCH_STATUSES}.")
        return value

    def __repr__(self) -> str:
        return (
            f"<Match id={self.id} donation_id={self.donation_id} "
            f"ngo_id={self.ngo_org_id} status={self.status!r}>"
        )


# ---------------------------------------------------------------------------
# 7. Collections (Pickup Scheduling & Hashed OTP Handover)
# ---------------------------------------------------------------------------

class Collection(db.Model):
    """Pickup schedule, hashed handover OTP, and distribution confirmation."""

    __tablename__ = "collections"
    __table_args__ = (
        CheckConstraint(
            "status IN ('Scheduled', 'OTP_Pending', 'Collected', 'Distributed', "
            "'Completed', 'Failed', 'Cancelled')",
            name="valid_collection_status",
        ),
        CheckConstraint("otp_attempts >= 0", name="non_negative_otp_attempts"),
    )

    id = db.Column(db.Integer, primary_key=True)
    donation_id = db.Column(
        db.Integer, db.ForeignKey("donations.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    match_id = db.Column(
        db.Integer, db.ForeignKey("matches.id", ondelete="RESTRICT"), unique=True, nullable=False
    )
    ngo_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    scheduled_pickup_at = db.Column(db.DateTime(timezone=True), nullable=True)

    # Hashed handover OTP (plain-text OTP is NEVER stored in the database)
    handover_otp_hash = db.Column(db.String(255), nullable=True)
    otp_expires_at = db.Column(db.DateTime(timezone=True), nullable=True)
    otp_attempts = db.Column(db.Integer, nullable=False, default=0)
    otp_verified_at = db.Column(db.DateTime(timezone=True), nullable=True)

    collected_at = db.Column(db.DateTime(timezone=True), nullable=True)
    handover_confirmed_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    collected_quantity = db.Column(db.Float, nullable=True)
    distributed_quantity = db.Column(db.Float, nullable=True)
    remaining_quantity = db.Column(db.Float, nullable=True)
    distributed_at = db.Column(db.DateTime(timezone=True), nullable=True)
    distribution_confirmed_by_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    completed_at = db.Column(db.DateTime(timezone=True), nullable=True)

    status = db.Column(db.String(30), nullable=False, default="Scheduled", index=True)
    failure_reason = db.Column(db.String(255), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    donation = db.relationship("Donation", back_populates="collection")
    match = db.relationship("Match", back_populates="collection")
    ngo_organisation = db.relationship(
        "Organisation", back_populates="collections", foreign_keys=[ngo_org_id]
    )
    handover_confirmed_by = db.relationship(
        "User", foreign_keys=[handover_confirmed_by_user_id]
    )
    distribution_confirmed_by = db.relationship(
        "User", foreign_keys=[distribution_confirmed_by_user_id]
    )

    @validates("status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in COLLECTION_STATUSES:
            raise ValueError(f"Collection status must be one of {COLLECTION_STATUSES}.")
        return value

    def set_handover_otp(self, raw_otp: str, expires_at: datetime) -> None:
        """Hash and store a handover OTP; never persist plain-text OTPs."""
        cleaned = (raw_otp or "").strip()
        if len(cleaned) < 4:
            raise ValueError("Handover OTP must be at least 4 characters.")
        self.handover_otp_hash = generate_password_hash(cleaned)
        self.otp_expires_at = _ensure_utc(expires_at)
        self.otp_attempts = 0
        self.otp_verified_at = None

    def verify_handover_otp(
        self, raw_otp: str, max_attempts: int = 5, now: datetime | None = None
    ) -> bool:
        """Verify candidate OTP against stored hash while enforcing expiry, reuse, and attempt limits."""
        current_time = _ensure_utc(now or utc_now())
        if self.otp_verified_at is not None:
            return False
        if not self.handover_otp_hash or not self.otp_expires_at:
            return False
        if self.otp_attempts >= max_attempts:
            return False
        if current_time > _ensure_utc(self.otp_expires_at):
            return False

        self.otp_attempts += 1
        if check_password_hash(self.handover_otp_hash, (raw_otp or "").strip()):
            self.otp_verified_at = current_time
            return True
        return False

    def __repr__(self) -> str:
        return f"<Collection id={self.id} donation_id={self.donation_id} status={self.status!r}>"


# ---------------------------------------------------------------------------
# 8. Voice Sessions (Web Mic, Text & Phone Call — No Raw Audio Stored)
# ---------------------------------------------------------------------------

class VoiceSession(db.Model):
    """Multilingual voice/call conversation state without storing raw audio."""

    __tablename__ = "voice_sessions"
    __table_args__ = (
        CheckConstraint(
            "channel IN ('web_mic', 'web_text', 'phone_call')",
            name="valid_voice_channel",
        ),
        CheckConstraint(
            "language IN ('en', 'hi', 'kn')",
            name="valid_voice_language",
        ),
        CheckConstraint(
            "status IN ('active', 'awaiting_confirmation', 'confirmed', 'abandoned')",
            name="valid_voice_status",
        ),
        CheckConstraint(
            "raw_audio_retained = 0",
            name="no_raw_audio_by_default",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    donation_id = db.Column(
        db.Integer, db.ForeignKey("donations.id", ondelete="SET NULL"), nullable=True
    )

    channel = db.Column(db.String(20), nullable=False)
    language = db.Column(db.String(10), nullable=False, default="en")
    call_sid = db.Column(db.String(100), nullable=True, index=True)
    caller_number_masked = db.Column(db.String(30), nullable=True)

    consent_given = db.Column(db.Boolean, nullable=False, default=False)
    raw_audio_retained = db.Column(db.Boolean, nullable=False, default=False)

    transcript_json = db.Column(db.JSON, nullable=False, default=list)
    extracted_fields_json = db.Column(db.JSON, nullable=False, default=dict)
    missing_fields_json = db.Column(db.JSON, nullable=False, default=list)

    status = db.Column(db.String(30), nullable=False, default="active", index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    # Relationships
    user = db.relationship("User", back_populates="voice_sessions")
    donation = db.relationship("Donation", back_populates="voice_session")

    @validates("channel")
    def _validate_channel(self, _key: str, value: str) -> str:
        if value not in VOICE_CHANNELS:
            raise ValueError(f"Voice channel must be one of {VOICE_CHANNELS}.")
        return value

    @validates("language")
    def _validate_language(self, _key: str, value: str) -> str:
        if value not in SUPPORTED_LANGUAGES:
            raise ValueError(f"Language must be one of {SUPPORTED_LANGUAGES}.")
        return value

    @validates("status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in VOICE_SESSION_STATUSES:
            raise ValueError(f"Voice session status must be one of {VOICE_SESSION_STATUSES}.")
        return value

    @validates("raw_audio_retained")
    def _validate_no_raw_audio(self, _key: str, value: bool) -> bool:
        if value:
            raise ValueError("Raw audio retention is disabled by policy.")
        return False

    def __repr__(self) -> str:
        return f"<VoiceSession id={self.id} channel={self.channel!r} lang={self.language!r}>"


# ---------------------------------------------------------------------------
# 9. Notifications
# ---------------------------------------------------------------------------

class Notification(db.Model):
    """In-app notifications for donors, NGOs, and administrators."""

    __tablename__ = "notifications"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    title = db.Column(db.String(150), nullable=False)
    message = db.Column(db.Text, nullable=False)
    category = db.Column(db.String(40), nullable=False, default="general")
    related_entity_type = db.Column(db.String(40), nullable=True)
    related_entity_id = db.Column(db.Integer, nullable=True)
    is_read = db.Column(db.Boolean, nullable=False, default=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    # Relationships
    user = db.relationship("User", back_populates="notifications")

    def __repr__(self) -> str:
        return f"<Notification id={self.id} user_id={self.user_id} read={self.is_read}>"


# ---------------------------------------------------------------------------
# 10. Impact Records
# ---------------------------------------------------------------------------

class ImpactRecord(db.Model):
    """Verified redistribution impact recorded only after completed donations."""

    __tablename__ = "impact_records"
    __table_args__ = (
        CheckConstraint("actual_quantity > 0", name="positive_impact_quantity"),
        CheckConstraint("estimated_meals >= 0", name="non_negative_estimated_meals"),
        CheckConstraint("estimated_value_inr >= 0", name="non_negative_estimated_value"),
    )

    id = db.Column(db.Integer, primary_key=True)
    donation_id = db.Column(
        db.Integer, db.ForeignKey("donations.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    donor_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    ngo_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="RESTRICT"), nullable=False, index=True
    )

    actual_quantity = db.Column(db.Float, nullable=False)
    quantity_unit = db.Column(db.String(30), nullable=False)
    estimated_meals = db.Column(db.Integer, nullable=False, default=0)
    estimated_value_inr = db.Column(db.Float, nullable=False, default=0.0)
    estimation_methodology = db.Column(db.String(255), nullable=False)
    verified_completed = db.Column(db.Boolean, nullable=False, default=True)
    recorded_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    # Relationships
    donation = db.relationship("Donation", back_populates="impact_record")
    donor_organisation = db.relationship("Organisation", foreign_keys=[donor_org_id])
    ngo_organisation = db.relationship("Organisation", foreign_keys=[ngo_org_id])

    def __repr__(self) -> str:
        return (
            f"<ImpactRecord id={self.id} donation_id={self.donation_id} "
            f"meals={self.estimated_meals}>"
        )


# ---------------------------------------------------------------------------
# 11. Verification-Gated Onboarding Profiles & Dual-Channel OTP Tokens
# ---------------------------------------------------------------------------

PROFILE_VERIFICATION_STATUSES = (
    "pending",
    "pending_verification",
    "pending_approval",
    "approved",
    "rejected",
    "needs_info",
)

ADDITIONAL_DOC_TYPES = (
    "PAN",
    "Govt ID Proof",
    "Trust Deed",
    "80G/12A",
)


class NGOProfile(db.Model):
    """Express 2-hour SLA and dual-OTP gated onboarding profile for NGOs."""

    __tablename__ = "ngo_profiles"
    __table_args__ = (
        CheckConstraint(
            "verification_status IN ('pending', 'pending_verification', 'pending_approval', 'approved', 'rejected', 'needs_info')",
            name="valid_ngo_profile_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    organisation_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="SET NULL"), nullable=True
    )

    org_name = db.Column(db.String(200), nullable=False)
    reg_number = db.Column(db.String(100), nullable=False)
    official_email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    is_email_verified = db.Column(db.Boolean, nullable=False, default=False)
    contact_phone = db.Column(db.String(20), unique=True, nullable=False, index=True)
    is_phone_verified = db.Column(db.Boolean, nullable=False, default=False)

    certificate_doc_path = db.Column(db.String(255), nullable=False)
    certificate_doc_url = db.Column(db.String(255), nullable=False)
    additional_doc_type = db.Column(db.String(50), nullable=False)
    additional_doc_path = db.Column(db.String(255), nullable=False)
    supporting_doc_url = db.Column(db.String(255), nullable=False)

    verification_status = db.Column(
        db.String(30), nullable=False, default="pending", index=True
    )
    is_authorized = db.Column(db.Boolean, nullable=False, default=False)
    rejection_reason = db.Column(db.Text, nullable=True)

    submitted_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    verified_at = db.Column(db.DateTime(timezone=True), nullable=True)
    sla_deadline = db.Column(
        db.DateTime(timezone=True),
        nullable=False,
        default=lambda: utc_now() + timedelta(hours=2),
    )

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    user = db.relationship("User", foreign_keys=[user_id])
    organisation = db.relationship("Organisation", foreign_keys=[organisation_id])

    @validates("verification_status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in PROFILE_VERIFICATION_STATUSES:
            raise ValueError(f"verification_status must be one of {PROFILE_VERIFICATION_STATUSES}.")
        return value

    @validates("certificate_doc_path", "additional_doc_type", "additional_doc_path")
    def _validate_mandatory_docs(self, key: str, value: str) -> str:
        cleaned = (value or "").strip()
        if not cleaned:
            raise ValueError(f"NGOProfile field '{key}' cannot be empty.")
        return cleaned


class DonorProfile(db.Model):
    """Dual-OTP and business-proof gated onboarding profile for Hotels & Food Donors."""

    __tablename__ = "donor_profiles"
    __table_args__ = (
        CheckConstraint(
            "verification_status IN ('pending_verification', 'pending_approval', 'approved', 'rejected', 'needs_info')",
            name="valid_donor_profile_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    organisation_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="SET NULL"), nullable=True
    )

    business_name = db.Column(db.String(200), nullable=False)
    address = db.Column(db.Text, nullable=False)
    pincode = db.Column(db.String(12), nullable=False, index=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    formatted_address = db.Column(db.Text, nullable=True)
    landmark_notes = db.Column(db.String(255), nullable=True)
    location_accuracy_meters = db.Column(db.Float, nullable=True)
    official_phone = db.Column(db.String(20), unique=True, nullable=False, index=True)
    is_phone_verified = db.Column(db.Boolean, nullable=False, default=False)
    business_email = db.Column(db.String(255), unique=True, nullable=False, index=True)
    is_email_verified = db.Column(db.Boolean, nullable=False, default=False)
    website_url = db.Column(db.String(255), nullable=True)
    business_proof_doc_url = db.Column(db.String(255), nullable=False)

    verification_status = db.Column(
        db.String(30), nullable=False, default="pending_verification", index=True
    )
    rejection_reason = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now
    )

    user = db.relationship("User", foreign_keys=[user_id])
    organisation = db.relationship("Organisation", foreign_keys=[organisation_id])

    @validates("verification_status")
    def _validate_status(self, _key: str, value: str) -> str:
        if value not in PROFILE_VERIFICATION_STATUSES:
            raise ValueError(f"verification_status must be one of {PROFILE_VERIFICATION_STATUSES}.")
        return value


class OTPVerification(db.Model):
    """Hashed 6-digit OTP verification token for email and SMS/phone channels."""

    __tablename__ = "otp_verifications"
    __table_args__ = (
        CheckConstraint("otp_type IN ('email', 'phone')", name="valid_otp_type"),
    )

    id = db.Column(db.Integer, primary_key=True)
    identifier = db.Column(db.String(255), nullable=False, index=True)
    otp_code = db.Column(db.String(255), nullable=False)
    otp_type = db.Column(db.String(10), nullable=False)
    purpose = db.Column(db.String(30), nullable=False, default="registration", index=True)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    is_used = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    def set_otp(self, raw_code: str) -> None:
        """Hash and store a 6-digit OTP; never store plain text."""
        cleaned = (raw_code or "").strip()
        if len(cleaned) != 6 or not cleaned.isdigit():
            raise ValueError("OTP must be a 6-digit numeric code.")
        self.otp_code = generate_password_hash(cleaned)

    def verify_otp(self, raw_code: str, now: datetime | None = None) -> bool:
        """Verify OTP code against stored hash, expiry, and single-use flag."""
        current_time = _ensure_utc(now or utc_now())
        if self.is_used or not self.otp_code or not self.expires_at:
            return False
        if current_time > _ensure_utc(self.expires_at):
            return False
        return check_password_hash(self.otp_code, (raw_code or "").strip())


# ---------------------------------------------------------------------------
# 12. Partial Meal Claims
# ---------------------------------------------------------------------------

CLAIM_STATUSES = ("reserved", "picked_up", "cancelled")


class MealClaim(db.Model):
    """Partial or full meal claim allocated to a verified NGO."""

    __tablename__ = "meal_claims"
    __table_args__ = (
        CheckConstraint("claimed_meals >= 1", name="positive_claimed_meals"),
        CheckConstraint(
            "claim_status IN ('reserved', 'picked_up', 'cancelled')",
            name="valid_meal_claim_status",
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    donation_id = db.Column(
        db.Integer, db.ForeignKey("donations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ngo_org_id = db.Column(
        db.Integer, db.ForeignKey("organisations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ngo_profile_id = db.Column(
        db.Integer, db.ForeignKey("ngo_profiles.id", ondelete="SET NULL"), nullable=True
    )
    claimed_meals = db.Column(db.Integer, nullable=False)
    claim_status = db.Column(db.String(20), nullable=False, default="reserved", index=True)
    claimed_at = db.Column(db.DateTime(timezone=True), nullable=False, default=utc_now)

    donation = db.relationship("Donation", back_populates="meal_claims")
    ngo_organisation = db.relationship("Organisation", foreign_keys=[ngo_org_id])
    ngo_profile = db.relationship("NGOProfile", foreign_keys=[ngo_profile_id])
