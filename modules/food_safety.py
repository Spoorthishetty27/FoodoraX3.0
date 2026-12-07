"""Food information and safety warning helpers for FoodoraX.

IMPORTANT: FoodoraX and any AI features NEVER certify food as safe.
This module only surfaces missing-information alerts and human-review notices.
"""

from __future__ import annotations

from datetime import datetime, timezone

SAFETY_DISCLAIMER = (
    "FoodoraX records donor-provided food details for coordination only and does "
    "not certify food as safe. Donors and receiving NGOs must perform responsible "
    "human inspection and follow applicable food-safety regulations."
)

VALID_STORAGE_CONDITIONS = (
    "refrigerated",
    "hot_held",
    "room_temperature",
    "frozen",
    "dry_ambient",
    "unknown",
)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def assess_food_safety(
    *,
    food_category: str,
    storage_conditions: str | None,
    prepared_at: datetime | None = None,
    allergen_info: str | None = None,
    packaging_info: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Evaluate missing food metadata and return human-review warnings."""
    warnings: list[str] = []
    cleaned_storage = (storage_conditions or "").strip()
    if not cleaned_storage or cleaned_storage.lower() == "unknown":
        warnings.append(
            "Storage conditions are unspecified; verify temperature and handling at handover."
        )

    return {
        "needs_human_review": len(warnings) > 0,
        "warnings": warnings,
        "safety_disclaimer": SAFETY_DISCLAIMER,
    }
