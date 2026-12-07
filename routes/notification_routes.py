"""REST API endpoints for user-scoped in-app notifications (/api/notifications)."""

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

from modules.authentication import csrf
from modules.notifications import (
    NotificationError,
    get_unread_count,
    list_notifications_for_user,
    mark_all_notifications_read,
    mark_notification_read,
    serialize_notification,
)

notification_bp = Blueprint("notifications", __name__, url_prefix="/api/notifications")
csrf.exempt(notification_bp)


@notification_bp.get("")
@login_required
def api_list_notifications():
    unread_only = request.args.get("unread_only", "").lower() in {"1", "true", "yes"}
    items = list_notifications_for_user(current_user, unread_only=unread_only)
    return (
        jsonify(
            {
                "data": {
                    "unread_count": get_unread_count(current_user),
                    "notifications": [serialize_notification(n) for n in items],
                }
            }
        ),
        200,
    )


@notification_bp.post("/<int:notification_id>/read")
@login_required
def api_mark_read(notification_id: int):
    try:
        notif = mark_notification_read(current_user, notification_id)
    except NotificationError as err:
        return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code
    return jsonify({"data": {"notification": serialize_notification(notif)}}), 200


@notification_bp.post("/read-all")
@login_required
def api_mark_all_read():
    count = mark_all_notifications_read(current_user)
    return jsonify({"data": {"marked_read": count}}), 200
