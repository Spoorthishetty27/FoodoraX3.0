"""Address validation, internal geocoding, distance, and nearby NGO discovery."""

from __future__ import annotations

import math
from typing import Any

import requests
from flask import current_app

from database import db
from database.models import Address, Donation, MealClaim, Organisation, utc_now

EARTH_RADIUS_KM = 6371.0

REQUIRED_ADDRESS_FIELDS = (
    "building_or_org_name",
    "street_address",
    "area_locality",
    "city",
    "state",
    "pin_code",
)

# Simple in-process cache to avoid repeated identical geocoding API calls.
_GEOCODE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


class LocationError(Exception):
    """Domain error for address validation, geocoding, or permission issues."""

    def __init__(self, message: str, status_code: int = 400, code: str = "location_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def clear_geocode_cache() -> None:
    """Clear the in-memory geocoding cache (useful in tests)."""
    _GEOCODE_CACHE.clear()


def _validate_coordinates(latitude: Any, longitude: Any) -> tuple[float, float]:
    """Validate coordinate bounds server-side before trusting any lat/lon values."""
    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError) as exc:
        raise LocationError("Coordinates must be valid numbers.", 400, "invalid_coordinates") from exc

    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise LocationError("Coordinates must be finite numbers.", 400, "invalid_coordinates")
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
        raise LocationError(
            "Coordinates are out of geographic range (-90..90, -180..180).",
            400,
            "coordinates_out_of_range",
        )
    return lat, lon


def haversine_distance_km(
    lat1: float | None,
    lon1: float | None,
    lat2: float | None,
    lon2: float | None,
) -> float | None:
    """Calculate approximate straight-line (Haversine) distance in km.

    Returns None safely if either coordinate pair is missing or invalid.
    Note: Straight-line distance is NOT actual road travel distance.
    """
    if lat1 is None or lon1 is None or lat2 is None or lon2 is None:
        return None
    try:
        lat1_f, lon1_f = _validate_coordinates(lat1, lon1)
        lat2_f, lon2_f = _validate_coordinates(lat2, lon2)
    except LocationError:
        return None

    phi1 = math.radians(lat1_f)
    phi2 = math.radians(lat2_f)
    d_phi = math.radians(lat2_f - lat1_f)
    d_lambda = math.radians(lon2_f - lon1_f)

    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * (math.sin(d_lambda / 2.0) ** 2)
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(EARTH_RADIUS_KM * c, 2)


def validate_postal_address(payload: dict) -> dict[str, str | None]:
    """Validate user-entered postal address fields; reject manual coordinates."""
    if not isinstance(payload, dict):
        raise LocationError("Address payload must be a JSON object or form.", 400)

    if "latitude" in payload or "longitude" in payload:
        raise LocationError(
            "Users must not enter latitude or longitude manually; provide a postal address.",
            status_code=400,
            code="manual_coordinates_not_allowed",
        )

    cleaned: dict[str, str | None] = {}
    missing: list[str] = []
    for field in REQUIRED_ADDRESS_FIELDS:
        val = str(payload.get(field, "")).strip()
        if not val:
            missing.append(field)
        cleaned[field] = val

    if "country" in payload:
        country_val = str(payload.get("country", "")).strip()
        if not country_val:
            missing.append("country")
        cleaned["country"] = country_val
    else:
        cleaned["country"] = "India"

    if missing:
        raise LocationError(
            f"Missing required address fields: {', '.join(missing)}.",
            status_code=422,
            code="incomplete_address",
        )

    pin_code = str(cleaned["pin_code"])
    if not (4 <= len(pin_code) <= 12) or not any(ch.isdigit() for ch in pin_code):
        raise LocationError(
            "PIN / postal code must be 4 to 12 characters and include digits.",
            status_code=422,
            code="invalid_pin_code",
        )

    landmark = str(payload.get("landmark", "")).strip()
    cleaned["landmark"] = landmark or None
    return cleaned


def _query_nominatim_search(query: str) -> dict[str, Any]:
    """Call configurable Nominatim-compatible geocoding search endpoint."""
    provider = current_app.config.get("GEOCODER_PROVIDER", "nominatim")
    base_url = current_app.config.get(
        "GEOCODER_BASE_URL", "https://nominatim.openstreetmap.org"
    ).rstrip("/")
    user_agent = current_app.config.get("GEOCODER_USER_AGENT", "FoodoraX-App/1.0")
    timeout = current_app.config.get("GEOCODER_TIMEOUT", 8)
    api_key = current_app.config.get("GEOCODER_API_KEY", "")

    params: dict[str, Any] = {
        "q": query,
        "format": "jsonv2",
        "limit": 3,
        "addressdetails": 1,
    }
    if api_key:
        params["key"] = api_key

    try:
        response = requests.get(
            f"{base_url}/search",
            params=params,
            headers={"User-Agent": user_agent},
            timeout=timeout,
        )
        response.raise_for_status()
        results = response.json()
    except (requests.RequestException, ValueError):
        return {
            "status": "failed",
            "latitude": None,
            "longitude": None,
            "provider": provider,
            "formatted_address": None,
            "error": "Geocoding service is unavailable or timed out.",
            "service_error": True,
        }

    if not isinstance(results, list) or len(results) == 0:
        return {
            "status": "failed",
            "latitude": None,
            "longitude": None,
            "provider": provider,
            "formatted_address": None,
            "error": "No matching location found for this postal address.",
            "service_error": False,
        }

    valid_candidates: list[dict[str, Any]] = []
    for item in results:
        try:
            lat, lon = _validate_coordinates(item.get("lat"), item.get("lon"))
            valid_candidates.append(
                {
                    "latitude": lat,
                    "longitude": lon,
                    "formatted_address": item.get("display_name"),
                }
            )
        except LocationError:
            continue

    if not valid_candidates:
        return {
            "status": "failed",
            "latitude": None,
            "longitude": None,
            "provider": provider,
            "formatted_address": None,
            "error": "Geocoding provider returned invalid coordinates.",
            "service_error": False,
        }

    # Check if top two matches point to significantly different places (> 15 km apart)
    if len(valid_candidates) > 1:
        spread = haversine_distance_km(
            valid_candidates[0]["latitude"],
            valid_candidates[0]["longitude"],
            valid_candidates[1]["latitude"],
            valid_candidates[1]["longitude"],
        )
        if spread is not None and spread > 15.0:
            return {
                "status": "ambiguous",
                "latitude": None,
                "longitude": None,
                "provider": provider,
                "formatted_address": None,
                "suggestions": [c["formatted_address"] for c in valid_candidates],
                "error": "Address matched multiple distant locations; please add a landmark or verify PIN code.",
                "service_error": False,
            }

    best = valid_candidates[0]
    return {
        "status": "resolved",
        "latitude": best["latitude"],
        "longitude": best["longitude"],
        "provider": provider,
        "formatted_address": best["formatted_address"],
        "error": None,
        "service_error": False,
    }


def geocode_postal_query(query: str, *, use_cache: bool = True) -> dict[str, Any]:
    """Geocode a postal query string with caching and clean failure handling."""
    provider = current_app.config.get("GEOCODER_PROVIDER", "nominatim")
    normalized = " ".join(query.strip().lower().split())
    cache_key = (provider, normalized)

    if use_cache and cache_key in _GEOCODE_CACHE:
        cached = dict(_GEOCODE_CACHE[cache_key])
        cached["cached"] = True
        return cached

    result = _query_nominatim_search(query)
    result["cached"] = False
    if result["status"] == "resolved" and use_cache:
        _GEOCODE_CACHE[cache_key] = dict(result)
    return result


def geocode_address_fields(cleaned: dict[str, str | None]) -> dict[str, Any]:
    """Geocode structured postal fields, falling back once to area/city/PIN if needed."""
    full_query = ", ".join(
        str(cleaned[field])
        for field in (
            "building_or_org_name",
            "street_address",
            "area_locality",
            "city",
            "state",
            "pin_code",
            "country",
        )
        if cleaned.get(field)
    )
    result = geocode_postal_query(full_query)
    if result["status"] in {"resolved", "ambiguous"} or result.get("service_error"):
        return result

    # Fallback query omits building/street in case local building names aren't indexed
    fallback_query = ", ".join(
        str(cleaned[field])
        for field in ("area_locality", "city", "state", "pin_code", "country")
        if cleaned.get(field)
    )
    if fallback_query and fallback_query != full_query:
        return geocode_postal_query(fallback_query)
    return result


def reverse_geocode_coordinates(latitude: Any, longitude: Any) -> dict[str, Any]:
    """Validate browser-supplied pin coordinates and convert to normal postal fields."""
    lat, lon = _validate_coordinates(latitude, longitude)
    provider = current_app.config.get("GEOCODER_PROVIDER", "nominatim")
    base_url = current_app.config.get(
        "GEOCODER_BASE_URL", "https://nominatim.openstreetmap.org"
    ).rstrip("/")
    user_agent = current_app.config.get("GEOCODER_USER_AGENT", "FoodoraX-App/1.0")
    timeout = current_app.config.get("GEOCODER_TIMEOUT", 8)

    try:
        response = requests.get(
            f"{base_url}/reverse",
            params={"lat": lat, "lon": lon, "format": "jsonv2", "addressdetails": 1},
            headers={"User-Agent": user_agent},
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise LocationError(
            "Reverse geocoding service is unavailable right now.",
            status_code=503,
            code="geocoder_unavailable",
        ) from exc

    if not isinstance(payload, dict) or payload.get("error"):
        raise LocationError(
            "Unable to convert that map pin into a postal address.",
            status_code=422,
            code="reverse_geocode_failed",
        )

    addr = payload.get("address") or {}
    area = (
        addr.get("suburb")
        or addr.get("neighbourhood")
        or addr.get("quarter")
        or addr.get("village")
        or ""
    )
    street = " ".join(
        part for part in (addr.get("house_number"), addr.get("road")) if part
    ).strip()
    city = addr.get("city") or addr.get("town") or addr.get("state_district") or ""

    return {
        "building_or_org_name": payload.get("name") or addr.get("amenity") or "",
        "street_address": street or area,
        "area_locality": area or city,
        "landmark": addr.get("amenity") or "",
        "city": city,
        "state": addr.get("state") or "",
        "pin_code": addr.get("postcode") or "",
        "country": addr.get("country") or "India",
        "formatted_address": payload.get("display_name") or "",
        "provider": provider,
    }


def _address_fields_unchanged(existing: Address, cleaned: dict[str, str | None]) -> bool:
    return (
        existing.building_or_org_name == cleaned["building_or_org_name"]
        and existing.street_address == cleaned["street_address"]
        and existing.area_locality == cleaned["area_locality"]
        and (existing.landmark or None) == cleaned["landmark"]
        and existing.city == cleaned["city"]
        and existing.state == cleaned["state"]
        and existing.pin_code == cleaned["pin_code"]
        and (existing.country or "India") == cleaned["country"]
    )


def get_primary_address(organisation_id: int) -> Address | None:
    """Fetch the primary postal address for an organisation."""
    return (
        Address.query.filter_by(organisation_id=organisation_id)
        .order_by(Address.id.asc())
        .first()
    )


def save_or_update_organisation_address(
    organisation: Organisation, payload: dict
) -> tuple[Address, dict[str, Any]]:
    """Save or update an organisation's postal address safely without duplicates."""
    cleaned = validate_postal_address(payload)
    existing = get_primary_address(organisation.id)

    # Avoid unnecessary repeated geocoding API requests when unchanged & resolved
    if (
        existing is not None
        and _address_fields_unchanged(existing, cleaned)
        and existing.geocoding_status == "resolved"
        and existing.latitude is not None
        and existing.longitude is not None
    ):
        return existing, {
            "status": "resolved",
            "cached": True,
            "skipped_geocoding": True,
            "provider": existing.geocoding_provider,
            "formatted_address": existing.formatted_address,
            "error": None,
        }

    address = existing or Address(organisation_id=organisation.id)
    address.building_or_org_name = str(cleaned["building_or_org_name"])
    address.street_address = str(cleaned["street_address"])
    address.area_locality = str(cleaned["area_locality"])
    address.landmark = cleaned["landmark"]
    address.city = str(cleaned["city"])
    address.state = str(cleaned["state"])
    address.pin_code = str(cleaned["pin_code"])
    address.country = str(cleaned["country"])
    address.is_private = organisation.org_type == "donor"

    geocode_result = geocode_address_fields(cleaned)
    if geocode_result["status"] == "resolved":
        address.set_internal_coordinates(
            latitude=geocode_result["latitude"],
            longitude=geocode_result["longitude"],
            provider=geocode_result["provider"],
            formatted_address=geocode_result.get("formatted_address"),
        )
    else:
        # Never invent coordinates when geocoding fails or is ambiguous
        address.latitude = None
        address.longitude = None
        address.geocoding_status = geocode_result["status"]
        address.geocoding_provider = geocode_result["provider"]
        address.formatted_address = None
        address.geocoded_at = utc_now()

    if existing is None:
        db.session.add(address)
    db.session.commit()
    return address, geocode_result


def find_nearby_verified_ngos(
    origin_lat: float | None,
    origin_lon: float | None,
    radius_km: float | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return verified, active, available NGOs within radius_km sorted by distance."""
    if origin_lat is None or origin_lon is None:
        raise LocationError(
            "Origin address does not have resolved coordinates yet.",
            status_code=422,
            code="origin_not_geocoded",
        )

    _validate_coordinates(origin_lat, origin_lon)
    default_radius = float(current_app.config.get("DEFAULT_SEARCH_RADIUS_KM", 15.0))
    search_radius = float(radius_km) if radius_km is not None else default_radius
    if not (0.5 <= search_radius <= 500.0):
        raise LocationError(
            "Search radius must be between 0.5 and 500 km.",
            status_code=400,
            code="invalid_radius",
        )

    verified_ngos = Organisation.eligible_ngos_query().all()
    results: list[dict[str, Any]] = []

    for ngo in verified_ngos:
        addr = get_primary_address(ngo.id)
        if addr is None or addr.geocoding_status != "resolved":
            continue

        dist_km = haversine_distance_km(origin_lat, origin_lon, addr.latitude, addr.longitude)
        if dist_km is None or dist_km > search_radius:
            continue

        results.append(
            {
                "ngo_id": ngo.id,
                "name": ngo.name,
                "max_capacity_portions": ngo.max_capacity_portions,
                "accepted_food_categories": ngo.accepted_food_categories or [],
                "approximate_distance_km": dist_km,
                "distance_note": "Approximate straight-line distance (Haversine); actual road travel distance may differ.",
                "address": addr.to_dict(include_private=False),
            }
        )

    results.sort(key=lambda item: item["approximate_distance_km"])
    return results[: max(1, min(limit, 100))]


def search_postal_locations(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Search addresses/pincodes via geocoding provider for interactive map snapping."""
    cleaned = (query or "").strip()
    if len(cleaned) < 2:
        raise LocationError("Enter at least 2 characters to search an address or pincode.", 400)

    base_url = current_app.config.get(
        "GEOCODER_BASE_URL", "https://nominatim.openstreetmap.org"
    ).rstrip("/")
    user_agent = current_app.config.get("GEOCODER_USER_AGENT", "FoodoraX-App/1.0")
    timeout = current_app.config.get("GEOCODER_TIMEOUT", 8)
    api_key = current_app.config.get("GEOCODER_API_KEY", "")

    params: dict[str, Any] = {
        "q": cleaned,
        "format": "jsonv2",
        "limit": max(1, min(limit, 8)),
        "addressdetails": 1,
    }
    if api_key:
        params["key"] = api_key

    try:
        response = requests.get(
            f"{base_url}/search",
            params=params,
            headers={"User-Agent": user_agent},
            timeout=timeout,
        )
        response.raise_for_status()
        items = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise LocationError("Location search service unavailable.", 503, "geocoder_unavailable") from exc

    results: list[dict[str, Any]] = []
    if isinstance(items, list):
        for item in items:
            try:
                lat, lon = _validate_coordinates(item.get("lat"), item.get("lon"))
            except LocationError:
                continue
            addr = item.get("address") or {}
            results.append(
                {
                    "lat": lat,
                    "lon": lon,
                    "display_name": item.get("display_name") or "",
                    "pincode": addr.get("postcode") or "",
                }
            )
    return results


def get_authorized_map_data(user) -> dict[str, Any]:
    """Build privacy-aware map markers and Leaflet config for an authenticated user."""
    map_config = {
        "tile_url": current_app.config.get(
            "MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        ),
        "attribution": current_app.config.get(
            "MAP_ATTRIBUTION", "&copy; OpenStreetMap contributors"
        ),
        "default_lat": float(current_app.config.get("MAP_DEFAULT_LAT", 12.9716)),
        "default_lon": float(current_app.config.get("MAP_DEFAULT_LON", 77.5946)),
        "default_radius_km": float(current_app.config.get("DEFAULT_SEARCH_RADIUS_KM", 15.0)),
    }

    own_address_data = None
    own_org = getattr(user, "organisation", None)
    if own_org is not None:
        own_addr = get_primary_address(own_org.id)
        if own_addr is not None:
            own_address_data = own_addr.to_dict(include_private=True)

    verified_ngo_markers: list[dict[str, Any]] = []
    for ngo in Organisation.eligible_ngos_query().all():
        addr = get_primary_address(ngo.id)
        if addr is None or addr.geocoding_status != "resolved":
            continue
        if addr.latitude is None or addr.longitude is None:
            continue
        verified_ngo_markers.append(
            {
                "ngo_id": ngo.id,
                "name": ngo.name,
                "max_capacity_portions": ngo.max_capacity_portions,
                "accepted_food_categories": ngo.accepted_food_categories or [],
                "area_locality": addr.area_locality,
                "city": addr.city,
                "pin_code": addr.pin_code,
                "latitude": addr.latitude,
                "longitude": addr.longitude,
            }
        )

    data: dict[str, Any] = {
        "map_config": map_config,
        "own_organisation": (
            {"id": own_org.id, "name": own_org.name, "org_type": own_org.org_type}
            if own_org is not None
            else None
        ),
        "own_address": own_address_data,
        "verified_ngos": verified_ngo_markers,
        "active_donations": [],
    }

    role = getattr(user, "role", None)
    active_batches = (
        Donation.query.filter(
            Donation.status.in_(("Available", "Matched")),
            Donation.meal_claim_status.in_(("available", "partially_claimed")),
        )
        .order_by(Donation.pickup_deadline.asc())
        .all()
    )
    for don in active_batches:
        addr = don.pickup_address
        lat = don.latitude if don.latitude is not None else (addr.latitude if addr else None)
        lon = don.longitude if don.longitude is not None else (addr.longitude if addr else None)
        if lat is None or lon is None:
            continue
        is_owner = own_org is not None and don.donor_org_id == own_org.id
        is_claimer = (
            own_org is not None
            and role == "ngo"
            and MealClaim.query.filter(
                MealClaim.donation_id == don.id,
                MealClaim.ngo_org_id == own_org.id,
                MealClaim.claim_status.in_(("reserved", "picked_up")),
            ).first()
            is not None
        )
        can_see_exact = role == "admin" or is_owner or is_claimer
        if role == "ngo" and (own_org is None or not own_org.is_eligible_for_matching):
            continue
        if role == "donor" and not is_owner:
            continue
        data["active_donations"].append(
            {
                "id": don.id,
                "food_name": don.food_name,
                "remaining_meals": don.remaining_meals
                if don.remaining_meals is not None
                else max(1, int(round(don.quantity))),
                "total_meals": don.total_meals
                if don.total_meals is not None
                else max(1, int(round(don.quantity))),
                "meal_claim_status": don.meal_claim_status or "available",
                "pincode": don.pincode or (addr.pin_code if addr else ""),
                "area_locality": addr.area_locality if addr else "",
                "city": addr.city if addr else "",
                "latitude": lat if can_see_exact else round(lat, 2),
                "longitude": lon if can_see_exact else round(lon, 2),
                "exact_pin_unlocked": can_see_exact,
            }
        )

    # Only Administrators may view donor locations across organisations
    if getattr(user, "role", None) == "admin":
        donor_markers: list[dict[str, Any]] = []
        donor_orgs = Organisation.query.filter_by(org_type="donor", is_active=True).all()
        for donor in donor_orgs:
            addr = get_primary_address(donor.id)
            if addr is None or addr.geocoding_status != "resolved":
                continue
            donor_markers.append(
                {
                    "donor_id": donor.id,
                    "name": donor.name,
                    "area_locality": addr.area_locality,
                    "city": addr.city,
                    "latitude": addr.latitude,
                    "longitude": addr.longitude,
                }
            )
        data["admin_donor_locations"] = donor_markers

    return data
