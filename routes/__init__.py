"""Flask Blueprint exports for FoodoraX."""

from routes.admin_routes import admin_bp
from routes.analytics_routes import analytics_bp
from routes.auth_routes import auth_bp
from routes.collection_routes import collection_bp
from routes.donation_routes import claims_bp, donation_bp
from routes.location_routes import geo_bp, location_bp
from routes.matching_routes import matching_bp
from routes.ngo_routes import ngo_bp
from routes.notification_routes import notification_bp
from routes.pages import pages_bp

__all__ = [
    "admin_bp",
    "analytics_bp",
    "auth_bp",
    "claims_bp",
    "collection_bp",
    "donation_bp",
    "geo_bp",
    "location_bp",
    "matching_bp",
    "ngo_bp",
    "notification_bp",
    "pages_bp",
]
