"""Location intelligence, geocoding, and nearby verified NGO endpoints."""

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from database import db
from database.models import Address
from modules.address_service import (
    LocationError,
    find_nearby_verified_ngos,
    get_authorized_map_data,
    get_primary_address,
    haversine_distance_km,
    reverse_geocode_coordinates,
    save_or_update_organisation_address,
    search_postal_locations,
    validate_postal_address,
)
from modules.authentication import limiter, roles_required

location_bp = Blueprint("locations", __name__, url_prefix="/api/locations")
geo_bp = Blueprint("geo", __name__, url_prefix="/api/geo")


def _error_response(err: LocationError):
    return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code


@location_bp.get("/address")
@login_required
def api_get_own_address():
    """Return the authenticated user's own organisation address."""
    org = current_user.organisation
    if org is None:
        return jsonify({"data": {"address": None}}), 200
    addr = get_primary_address(org.id)
    return (
        jsonify({"data": {"address": addr.to_dict(include_private=True) if addr else None}}),
        200,
    )


@location_bp.post("/validate")
@login_required
def api_validate_address():
    """Validate postal address fields without persisting or exposing coordinates."""
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": {"code": "invalid_json", "message": "Invalid JSON body."}}), 400
    try:
        cleaned = validate_postal_address(payload)
    except LocationError as err:
        return _error_response(err)
    return jsonify({"data": {"valid": True, "cleaned_address": cleaned}}), 200


@location_bp.post("/address")
@roles_required("donor", "ngo")
def api_save_address():
    """Save or update the logged-in organisation's postal address and geocode internally."""
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": {"code": "invalid_json", "message": "Invalid JSON body."}}), 400

    org = current_user.organisation
    if org is None:
        return (
            jsonify(
                {
                    "error": {
                        "code": "organisation_required",
                        "message": "An organisation profile is required to save an address.",
                    }
                }
            ),
            400,
        )

    try:
        address, geocode_result = save_or_update_organisation_address(org, payload)
    except LocationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "message": (
                    "Address saved and geocoded internally."
                    if geocode_result["status"] == "resolved"
                    else "Address saved, but coordinates could not be resolved yet."
                ),
                "data": {
                    "address": address.to_dict(include_private=True),
                    "geocoding": {
                        "status": geocode_result["status"],
                        "provider": geocode_result.get("provider"),
                        "cached": geocode_result.get("cached", False),
                        "error": geocode_result.get("error"),
                        "suggestions": geocode_result.get("suggestions", []),
                    },
                },
            }
        ),
        200,
    )


@location_bp.post("/reverse-geocode")
@login_required
def api_reverse_geocode():
    """Convert a validated map pin position into normal postal address fields."""
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": {"code": "invalid_json", "message": "Invalid JSON body."}}), 400

    try:
        postal_fields = reverse_geocode_coordinates(
            payload.get("latitude"), payload.get("longitude")
        )
    except LocationError as err:
        return _error_response(err)

    return jsonify({"data": {"postal_address": postal_fields}}), 200


@location_bp.get("/nearby-ngos")
@login_required
def api_nearby_ngos():
    """Find verified, active NGOs within a configurable radius of an authorized address."""
    address_id = request.args.get("address_id", type=int)
    radius_km = request.args.get("radius_km", type=float)
    limit = request.args.get("limit", default=20, type=int)

    if address_id is not None:
        origin_address = db.session.get(Address, address_id)
        if origin_address is None:
            return jsonify({"error": {"code": "not_found", "message": "Address not found."}}), 404

        own_org_id = current_user.organisation.id if current_user.organisation else None
        if current_user.role != "admin" and origin_address.organisation_id != own_org_id:
            return (
                jsonify(
                    {
                        "error": {
                            "code": "forbidden",
                            "message": "You are not authorised to query another organisation's private address.",
                        }
                    }
                ),
                403,
            )
    else:
        org = current_user.organisation
        origin_address = get_primary_address(org.id) if org else None
        if origin_address is None:
            return (
                jsonify(
                    {
                        "error": {
                            "code": "address_required",
                            "message": "Save your organisation's postal address first.",
                        }
                    }
                ),
                422,
            )

    try:
        ngos = find_nearby_verified_ngos(
            origin_address.latitude,
            origin_address.longitude,
            radius_km=radius_km,
            limit=limit,
        )
    except LocationError as err:
        return _error_response(err)

    return (
        jsonify(
            {
                "data": {
                    "origin_city": origin_address.city,
                    "origin_area": origin_address.area_locality,
                    "count": len(ngos),
                    "nearby_ngos": ngos,
                }
            }
        ),
        200,
    )


@location_bp.get("/distance")
@login_required
def api_distance_to_ngo():
    """Calculate approximate straight-line distance from own address to a verified NGO."""
    ngo_id = request.args.get("ngo_id", type=int)
    if not ngo_id:
        return jsonify({"error": {"code": "missing_ngo_id", "message": "ngo_id is required."}}), 400

    org = current_user.organisation
    own_addr = get_primary_address(org.id) if org else None
    ngo_addr = get_primary_address(ngo_id)
    if own_addr is None or ngo_addr is None:
        return jsonify({"error": {"code": "address_missing", "message": "Address missing."}}), 422

    # Ensure target NGO is verified and active
    if not ngo_addr.organisation or not ngo_addr.organisation.is_eligible_for_matching:
        return (
            jsonify(
                {
                    "error": {
                        "code": "ngo_not_eligible",
                        "message": "Target NGO is not verified or active.",
                    }
                }
            ),
            404,
        )

    dist_km = haversine_distance_km(
        own_addr.latitude, own_addr.longitude, ngo_addr.latitude, ngo_addr.longitude
    )
    if dist_km is None:
        return (
            jsonify(
                {
                    "error": {
                        "code": "coordinates_missing",
                        "message": "Both addresses must be geocoded first.",
                    }
                }
            ),
            422,
        )

    return (
        jsonify(
            {
                "data": {
                    "ngo_id": ngo_id,
                    "approximate_distance_km": dist_km,
                    "distance_note": "Approximate straight-line distance (Haversine); actual road travel distance may differ.",
                }
            }
        ),
        200,
    )


@location_bp.get("/map-data")
@login_required
def api_map_data():
    """Return privacy-filtered Leaflet configuration and authorised markers."""
    return jsonify({"data": get_authorized_map_data(current_user)}), 200


@geo_bp.get("/reverse")
@limiter.limit("30 per minute")
def api_geo_reverse():
    """Convert map pin coordinates into human-readable postal address and pincode."""
    lat = request.args.get("lat")
    lon = request.args.get("lon")
    try:
        postal = reverse_geocode_coordinates(lat, lon)
    except LocationError as err:
        return _error_response(err)
    return (
        jsonify(
            {
                "data": {
                    "formatted_address": postal.get("formatted_address", ""),
                    "pincode": postal.get("pin_code", ""),
                    "postal_address": postal,
                }
            }
        ),
        200,
    )


@geo_bp.get("/search")
@limiter.limit("30 per minute")
def api_geo_search():
    """Search area, street, or pincode and return candidate coordinates for map pinning."""
    query = request.args.get("q", "")
    try:
        candidates = search_postal_locations(query)
    except LocationError as err:
        return _error_response(err)
    return jsonify({"data": {"results": candidates}}), 200
