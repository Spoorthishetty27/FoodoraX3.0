"""Application configuration for FoodoraX."""

from datetime import timedelta
import os

from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # Allows Phase 1 syntax/boot checks before pip install
    load_dotenv = None

BASE_DIR = Path(__file__).resolve().parent
(BASE_DIR / "instance").mkdir(exist_ok=True)
INSTANCE_DIR = BASE_DIR / "instance"

if load_dotenv is not None:
    load_dotenv(BASE_DIR / ".env")


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


class BaseConfig:
    """Shared defaults across all environments."""

    APP_NAME = "FoodoraX"
    APP_TAGLINE = "Speak. Connect. Share."

    SECRET_KEY = os.getenv("SECRET_KEY", "dev-only-insecure-key-change-in-env")
    PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:5000")

    # Database: SQLite inside instance/ by default; PostgreSQL via DATABASE_URL
    SQLALCHEMY_DATABASE_URI = os.getenv(
        "DATABASE_URL",
        f"sqlite:///{(INSTANCE_DIR / 'foodorax.db').as_posix()}",
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Session & CSRF Security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=12)
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = 3600
    RATELIMIT_ENABLED = True
    RATELIMIT_STORAGE_URI = "memory://"

    # Matching Engine Weights (transparent rule-based weighted scoring)
    MATCH_WEIGHT_DISTANCE = float(os.getenv("MATCH_WEIGHT_DISTANCE", "0.30"))
    MATCH_WEIGHT_CATEGORY = float(os.getenv("MATCH_WEIGHT_CATEGORY", "0.25"))
    MATCH_WEIGHT_CAPACITY = float(os.getenv("MATCH_WEIGHT_CAPACITY", "0.20"))
    MATCH_WEIGHT_DEADLINE = float(os.getenv("MATCH_WEIGHT_DEADLINE", "0.15"))
    MATCH_WEIGHT_AVAILABILITY = float(os.getenv("MATCH_WEIGHT_AVAILABILITY", "0.10"))
    MATCH_MAX_RADIUS_KM = float(os.getenv("MATCH_MAX_RADIUS_KM", os.getenv("DEFAULT_SEARCH_RADIUS_KM", "15")))

    # File Uploads (NGO & Donor Verification Documents)
    UPLOAD_FOLDER = str(BASE_DIR / "uploads" / "ngo_documents")
    VERIFICATION_DOCS_FOLDER = str(BASE_DIR / "uploads" / "verification_docs")
    MAX_CONTENT_LENGTH = int(os.getenv("MAX_UPLOAD_MB", "5")) * 1024 * 1024
    ALLOWED_UPLOAD_EXTENSIONS = {"pdf", "png", "jpg", "jpeg"}

    # Geocoding, Maps & Routing (kept separate from application logic)
    GEOCODER_PROVIDER = os.getenv("GEOCODER_PROVIDER", "nominatim")
    GEOCODER_BASE_URL = os.getenv(
        "GEOCODER_BASE_URL", "https://nominatim.openstreetmap.org"
    )
    GEOCODER_USER_AGENT = os.getenv(
        "GEOCODER_USER_AGENT",
        "FoodoraX-App/1.0 (dev-placeholder)",
    )
    GEOCODER_API_KEY = os.getenv("GEOCODER_API_KEY", "")
    GEOCODER_TIMEOUT = int(os.getenv("GEOCODER_TIMEOUT", "8"))
    DEFAULT_SEARCH_RADIUS_KM = float(os.getenv("DEFAULT_SEARCH_RADIUS_KM", "15"))
    MAP_TILE_URL = os.getenv(
        "MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    )
    MAP_ATTRIBUTION = os.getenv(
        "MAP_ATTRIBUTION", "&copy; OpenStreetMap contributors"
    )
    MAP_DEFAULT_LAT = float(os.getenv("MAP_DEFAULT_LAT", "12.9716"))
    MAP_DEFAULT_LON = float(os.getenv("MAP_DEFAULT_LON", "77.5946"))
    ROUTING_PROVIDER = os.getenv("ROUTING_PROVIDER", "osrm_public")
    OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org")

    # AI, Voice & Telephony (from environment variables only)
    LLM_PROVIDER = os.getenv("LLM_PROVIDER", "rule_fallback")
    LLM_API_KEY = os.getenv("LLM_API_KEY", "")
    LLM_MODEL = os.getenv("LLM_MODEL", "gemini-2.5-flash")
    STT_PROVIDER = os.getenv("STT_PROVIDER", "browser_or_mock")
    TTS_PROVIDER = os.getenv("TTS_PROVIDER", "browser_or_mock")
    SARVAM_API_KEY = os.getenv("SARVAM_API_KEY", "")

    TELEPHONY_PROVIDER = os.getenv("TELEPHONY_PROVIDER", "twilio")
    TWILIO_ACCOUNT_SID = os.getenv("TWILIO_ACCOUNT_SID", "")
    TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN", "")
    TWILIO_PHONE_NUMBER = os.getenv("TWILIO_PHONE_NUMBER", "")
    TELEPHONY_WEBHOOK_VALIDATE = _as_bool(
        os.getenv("TELEPHONY_WEBHOOK_VALIDATE"), default=True
    )

    # Handover OTP Rules
    OTP_EXPIRY_MINUTES = int(os.getenv("OTP_EXPIRY_MINUTES", "120"))
    OTP_MAX_ATTEMPTS = int(os.getenv("OTP_MAX_ATTEMPTS", "5"))

    # Static Administrator Credentials
    ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@foodorax.org")
    ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "AdminSecurePassword123!")


class DevelopmentConfig(BaseConfig):
    """Local development settings."""

    DEBUG = True
    SESSION_COOKIE_SECURE = False


class TestingConfig(BaseConfig):
    """Automated test suite settings."""

    TESTING = True
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"


class ProductionConfig(BaseConfig):
    """Production hardening settings."""

    DEBUG = False
    SESSION_COOKIE_SECURE = True


config_by_name = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
}
