"""The fate of an order queued in the Action Center, for the API key that queued it (fork sidecar).

A caller that was told ``mode: semi_auto`` with a ``pending_order_id`` asks here whether it was
approved, rejected or is still waiting, and which broker orders it became; it may also withdraw
its own still-pending order. Both touch one row of that key's own user. Approving stays in the
logged-in web pages, so this can never place an order.
"""

import json
from typing import Any

from database.action_center_db import get_user_pending_order, reject_pending_order
from database.auth_db import verify_api_key
from extensions import socketio
from services.pending_order_expiry import expire_if_due
from utils.logging import get_logger

logger = get_logger(__name__)


def get_pending_order_status(
    api_key: str, pending_order_id: int
) -> tuple[bool, dict[str, Any], int]:
    try:
        user_id = verify_api_key(api_key)
        if not user_id:
            return False, {"status": "error", "message": "Invalid openalgo apikey"}, 403
        # An entry past its expiry is withdrawn as soon as its owner asks after it.
        expire_if_due(pending_order_id, user_id)
        row = get_user_pending_order(pending_order_id, user_id)
        if row is None:
            return False, {"status": "error", "message": "Pending order not found"}, 404

        order_data = json.loads(row.order_data)
        summary = str(row.broker_order_id or "")
        # A very long basket is stored as "first (+N more)": the ids are then incomplete.
        truncated = " (+" in summary
        ids = [] if truncated else [part for part in summary.split(",") if part]
        return (
            True,
            {
                "status": "success",
                "data": {
                    "pending_order_id": row.id,
                    "api_type": row.api_type,
                    "order_status": row.status,
                    "broker_status": row.broker_status,
                    "broker_order_ids": ids,
                    "broker_order_ids_truncated": truncated,
                    "rejected_reason": row.rejected_reason,
                    # What was queued, so the caller can tell its own order from a later one
                    # that reused a deleted row's id.
                    "strategy": order_data.get("strategy"),
                    "orders": order_data.get("orders"),
                },
            },
            200,
        )
    except Exception:
        logger.exception("Could not read pending order status")
        return False, {"status": "error", "message": "Could not read the pending order"}, 500


def withdraw_pending_order(
    api_key: str, pending_order_id: int, strategy: str, reason: str
) -> tuple[bool, dict[str, Any], int]:
    """Reject a still-pending order that carries ``strategy``: the caller no longer wants it sent."""
    try:
        user_id = verify_api_key(api_key)
        if not user_id:
            return False, {"status": "error", "message": "Invalid openalgo apikey"}, 403
        row = get_user_pending_order(pending_order_id, user_id)
        if row is None or json.loads(row.order_data).get("strategy") != strategy:
            return False, {"status": "error", "message": "Pending order not found"}, 404
        if not reject_pending_order(pending_order_id, reason, f"api:{strategy}"[:255], user_id):
            return False, {"status": "error", "message": "The order is no longer pending"}, 409
        socketio.emit(
            "pending_order_updated",
            {"action": "rejected", "order_id": pending_order_id, "user_id": user_id},
        )
        return True, {"status": "success", "message": "Pending order withdrawn"}, 200
    except Exception:
        logger.exception("Could not withdraw pending order")
        return False, {"status": "error", "message": "Could not withdraw the pending order"}, 500
