"""Database-backed Donor, NGO, and Admin impact analytics for FoodoraX."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from database.models import (
    Collection,
    DONATION_STATUSES,
    Donation,
    ImpactRecord,
    Match,
    Organisation,
)


def _parse_date_bound(raw: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if len(text) == 10:
        text += "T23:59:59+00:00" if end_of_day else "T00:00:00+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_donor_analytics(donor_org_id: int) -> dict[str, Any]:
    """Compute real database analytics for a donor organisation."""
    donations = Donation.query.filter_by(donor_org_id=donor_org_id).all()
    collections = (
        Collection.query.join(Donation, Collection.donation_id == Donation.id)
        .filter(Donation.donor_org_id == donor_org_id)
        .all()
    )
    impacts = ImpactRecord.query.filter_by(donor_org_id=donor_org_id, verified_completed=True).all()

    food_collected = sum(float(c.collected_quantity or 0) for c in collections if c.collected_at is not None)
    food_distributed = sum(float(c.distributed_quantity or 0) for c in collections if c.distributed_at is not None)

    return {
        "total_donations": len(donations),
        "available_donations": sum(1 for d in donations if d.status in {"Available", "Matched"}),
        "accepted_donations": sum(1 for d in donations if d.status == "Accepted"),
        "collected_donations": sum(1 for d in donations if d.status in {"Collected", "Distributed", "Completed"}),
        "completed_donations": sum(1 for d in donations if d.status == "Completed"),
        "cancelled_donations": sum(1 for d in donations if d.status == "Cancelled"),
        "failed_donations": sum(1 for d in donations if d.status == "Collection Failed"),
        "expired_donations": sum(1 for d in donations if d.status == "Expired"),
        "food_collected_quantity": round(food_collected, 2),
        "food_distributed_quantity": round(food_distributed, 2),
        "estimated_meals": sum(i.estimated_meals for i in impacts),
        "estimated_value_inr": round(sum(i.estimated_value_inr for i in impacts), 2),
        "estimate_disclaimer": "Estimated meals and INR value apply only to verified Completed donations.",
    }


def get_ngo_analytics(ngo_org_id: int) -> dict[str, Any]:
    """Compute real database analytics for a verified NGO."""
    collections = Collection.query.filter_by(ngo_org_id=ngo_org_id).all()
    accepted_matches = Match.query.filter_by(ngo_org_id=ngo_org_id, status="Accepted").count()
    impacts = ImpactRecord.query.filter_by(ngo_org_id=ngo_org_id, verified_completed=True).all()

    return {
        "donations_accepted": accepted_matches,
        "pending_pickups": sum(1 for c in collections if c.status in {"Scheduled", "OTP_Pending"}),
        "food_collected_quantity": round(
            sum(float(c.collected_quantity or 0) for c in collections if c.collected_at is not None), 2
        ),
        "food_distributed_quantity": round(
            sum(float(c.distributed_quantity or 0) for c in collections if c.distributed_at is not None), 2
        ),
        "completed_distributions": sum(1 for c in collections if c.status == "Completed"),
        "failed_collections": sum(1 for c in collections if c.status == "Failed"),
        "estimated_meals": sum(i.estimated_meals for i in impacts),
        "estimate_disclaimer": "Estimated meals are computed strictly from completed distributions.",
    }


def get_admin_impact_analytics(
    *, start_date: str | None = None, end_date: str | None = None
) -> dict[str, Any]:
    """Compute platform-wide impact metrics, status breakdown, and monthly trends from SQLite."""
    start_dt = _parse_date_bound(start_date, end_of_day=False)
    end_dt = _parse_date_bound(end_date, end_of_day=True)

    don_query = Donation.query
    col_query = Collection.query
    imp_query = ImpactRecord.query.filter_by(verified_completed=True)

    if start_dt is not None:
        don_query = don_query.filter(Donation.created_at >= start_dt)
        col_query = col_query.filter(Collection.created_at >= start_dt)
        imp_query = imp_query.filter(ImpactRecord.recorded_at >= start_dt)
    if end_dt is not None:
        don_query = don_query.filter(Donation.created_at <= end_dt)
        col_query = col_query.filter(Collection.created_at <= end_dt)
        imp_query = imp_query.filter(ImpactRecord.recorded_at <= end_dt)

    donations = don_query.all()
    collections = col_query.all()
    impacts = imp_query.all()

    status_breakdown = {status: 0 for status in DONATION_STATUSES}
    monthly_counts: dict[str, dict[str, int]] = defaultdict(lambda: {"created": 0, "completed": 0})
    for d in donations:
        status_breakdown[d.status] = status_breakdown.get(d.status, 0) + 1
        if d.created_at is not None:
            month_key = d.created_at.strftime("%Y-%m")
            monthly_counts[month_key]["created"] += 1
            if d.status == "Completed":
                monthly_counts[month_key]["completed"] += 1

    monthly_trends = [
        {"month": month, **counts}
        for month, counts in sorted(monthly_counts.items())
    ]

    # Cancelled / Expired / Failed donations are never included in completed impact totals
    total_collected_qty = round(
        sum(
            float(c.collected_quantity or 0)
            for c in collections
            if c.collected_at is not None and c.donation and c.donation.status != "Cancelled"
        ),
        2,
    )
    total_distributed_qty = round(
        sum(
            float(c.distributed_quantity or 0)
            for c in collections
            if c.distributed_at is not None and c.donation and c.donation.status in {"Distributed", "Completed"}
        ),
        2,
    )

    return {
        "total_registered_donors": Organisation.query.filter_by(org_type="donor", is_active=True).count(),
        "total_verified_ngos": Organisation.eligible_ngos_query().count(),
        "total_donations": len(donations),
        "completed_donations": status_breakdown.get("Completed", 0),
        "cancelled_donations": status_breakdown.get("Cancelled", 0),
        "failed_collections": sum(1 for c in collections if c.status == "Failed"),
        "total_quantity_collected": total_collected_qty,
        "total_quantity_distributed": total_distributed_qty,
        "estimated_meals_served": sum(i.estimated_meals for i in impacts),
        "estimated_value_inr": round(sum(i.estimated_value_inr for i in impacts), 2),
        "status_breakdown": status_breakdown,
        "monthly_trends": monthly_trends,
        "methodology_notes": (
            "Quantities reflect actual recorded collections and distributions. "
            "Meal equivalents and INR values are estimates derived strictly from verified "
            "Completed donations; cancelled and expired donations are excluded. "
            "Carbon figures are intentionally omitted until verified lifecycle factors are configured."
        ),
    }
