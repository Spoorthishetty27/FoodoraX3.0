"""In-app notification service and unconfigured external channel adapters."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from database import db
from database.models import Donation, Match, Notification, utc_now


class NotificationError(Exception):
    """Domain error for notification queries or access control."""

    def __init__(self, message: str, status_code: int = 400, code: str = "notification_error"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def create_notification(
    *,
    user_id: int,
    title: str,
    message: str,
    category: str = "general",
    related_entity_type: str | None = None,
    related_entity_id: int | None = None,
    commit: bool = False,
) -> Notification:
    """Create a user-scoped in-app notification without exposing sensitive private details."""
    notif = Notification(
        user_id=user_id,
        title=title[:150],
        message=message,
        category=category,
        related_entity_type=related_entity_type,
        related_entity_id=related_entity_id,
    )
    db.session.add(notif)
    if commit:
        db.session.commit()
    return notif


def serialize_notification(notif: Notification) -> dict[str, Any]:
    return {
        "id": notif.id,
        "user_id": notif.user_id,
        "title": notif.title,
        "message": notif.message,
        "category": notif.category,
        "related_entity_type": notif.related_entity_type,
        "related_entity_id": notif.related_entity_id,
        "is_read": notif.is_read,
        "created_at": notif.created_at.isoformat() if notif.created_at else None,
    }


def list_notifications_for_user(user, *, unread_only: bool = False, limit: int = 50) -> list[Notification]:
    """Return notifications owned strictly by the authenticated user."""
    query = Notification.query.filter_by(user_id=user.id)
    if unread_only:
        query = query.filter_by(is_read=False)
    return query.order_by(Notification.created_at.desc()).limit(max(1, min(limit, 200))).all()


def get_unread_count(user) -> int:
    return Notification.query.filter_by(user_id=user.id, is_read=False).count()


def mark_notification_read(user, notification_id: int) -> Notification:
    notif = db.session.get(Notification, notification_id)
    if notif is None:
        raise NotificationError("Notification not found.", 404, "not_found")
    if notif.user_id != user.id:
        raise NotificationError("You can only access your own notifications.", 403, "forbidden")
    notif.is_read = True
    db.session.commit()
    return notif


def mark_all_notifications_read(user) -> int:
    updated = Notification.query.filter_by(user_id=user.id, is_read=False).update(
        {"is_read": True}, synchronize_session=False
    )
    db.session.commit()
    return int(updated)


def notify_approaching_deadlines(*, within_minutes: int = 60) -> int:
    """Create deadline-warning notifications for open/accepted donations nearing cutoff."""
    now = utc_now()
    cutoff = now + timedelta(minutes=within_minutes)
    donations = Donation.query.filter(
        Donation.status.in_(("Available", "Matched", "Accepted")),
        Donation.pickup_deadline > now,
        Donation.pickup_deadline <= cutoff,
    ).all()

    created_count = 0
    for donation in donations:
        donor_org = donation.donor_organisation
        if donor_org is not None:
            existing = Notification.query.filter_by(
                user_id=donor_org.user_id,
                category="deadline",
                related_entity_type="donation",
                related_entity_id=donation.id,
            ).first()
            if existing is None:
                create_notification(
                    user_id=donor_org.user_id,
                    title="Pickup Deadline Approaching",
                    message=f"Donation '{donation.food_name}' is approaching its pickup deadline.",
                    category="deadline",
                    related_entity_type="donation",
                    related_entity_id=donation.id,
                )
                created_count += 1

        accepted_match = Match.query.filter_by(donation_id=donation.id, status="Accepted").first()
        if accepted_match and accepted_match.ngo_organisation is not None:
            ngo_uid = accepted_match.ngo_organisation.user_id
            existing_ngo = Notification.query.filter_by(
                user_id=ngo_uid,
                category="deadline",
                related_entity_type="donation",
                related_entity_id=donation.id,
            ).first()
            if existing_ngo is None:
                create_notification(
                    user_id=ngo_uid,
                    title="Pickup Deadline Approaching",
                    message=f"Accepted pickup '{donation.food_name}' is nearing its pickup deadline.",
                    category="deadline",
                    related_entity_type="donation",
                    related_entity_id=donation.id,
                )
                created_count += 1

    if created_count > 0:
        db.session.commit()
    return created_count


class ExternalNotificationAdapter:
    """Placeholder interface for future Email/SMS providers (not active without credentials)."""

    channel_name = "unconfigured"

    def send(self, recipient: str, subject: str, body: str) -> dict[str, Any]:
        return {
            "delivered": False,
            "channel": self.channel_name,
            "status": "not_configured",
            "message": "External Email/SMS credentials are not configured; only in-app notifications are active.",
        }
