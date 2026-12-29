# services/order_router_service.py

from typing import Any

from database.action_center_db import create_pending_order
from database.auth_db import get_order_mode, verify_api_key
from extensions import socketio
from utils.logging import get_logger

# Initialize logger
logger = get_logger(__name__)

# Operations that should NEVER be queued
# Note: closeposition, cancelorder, cancelallorder, modifyorder are blocked in semi-auto mode
# The remaining operations (status checks, data retrieval) always execute immediately
IMMEDIATE_EXECUTION_OPERATIONS = {
    "closeallpositions",
    "closeposition",
    "cancelorder",
    "cancelallorder",
    "modifyorder",
    "orderstatus",
    "orderbook",
    "tradebook",
    "positions",
    "holdings",
    "funds",
    "openposition",
    # GTT: place is queueable; modify/cancel bypass the queue because a stale
    # queued action against an already-triggered GTT is unsafe (Phase 0.3).
    "modifygttorder",
    "cancelgttorder",
    "gttorderbook",
}


def should_route_to_pending(api_key: str, api_type: str | None = None) -> bool:
    """
    Check if orders should be routed to Action Center (pending orders)

    Args:
        api_key: OpenAlgo API key
        api_type: Type of operation (e.g., 'placeorder', 'closeposition', etc.)

    Returns:
        bool: True if orders should be queued, False if they should execute immediately

    Raises:
        Exception: the order mode could not be read, so the order must not be sent
    """
    try:
        # Operations that should always execute immediately (never queue)
        if api_type and api_type.lower() in IMMEDIATE_EXECUTION_OPERATIONS:
            logger.debug(
                f"Operation '{api_type}' will execute immediately (immediate execution operation)"
            )
            return False

        # Verify API key and get user ID
        user_id = verify_api_key(api_key)
        if not user_id:
            return False

        # Get order mode for user
        order_mode = get_order_mode(user_id)
        # Route to pending unless the mode is known to be auto: `queue_order` refuses an unreadable one with a
        # "not sent" answer (a raise here became HTTP 500, which a client must read as "maybe placed").
        is_semi_auto = order_mode != "auto"

        if is_semi_auto:
            logger.debug(
                f"Order will be routed to Action Center for user {user_id} (semi_auto mode)"
            )

        return is_semi_auto

    except Exception as e:
        logger.exception(f"Error checking order routing: {e}")
        # Never fall through to immediate execution: a semi-auto order needs approval
        raise


def is_semi_auto_user(api_key: str) -> bool:
    """True only when the order mode is known to be semi-auto (an unreadable one is not)."""
    return get_order_mode(verify_api_key(api_key)) == "semi_auto"


def queue_order(
    api_key: str, order_data: dict[str, Any], api_type: str
) -> tuple[bool, dict[str, Any], int]:
    """
    Queue an order to the Action Center (pending_orders table)

    Args:
        api_key: OpenAlgo API key
        order_data: Order data dictionary
        api_type: Type of order ('placeorder', 'smartorder', 'basketorder', 'splitorder')

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    try:
        # Verify API key and get user ID
        user_id = verify_api_key(api_key)
        if not user_id:
            logger.warning("Invalid API key for queuing order")
            return False, {"status": "error", "message": "Invalid API key"}, 403

        if get_order_mode(user_id) is None:
            return False, {"status": "error", "message": "Could not read the order mode; order not sent"}, 409

        # Create a copy of order data without apikey for storage
        order_data_clean = order_data.copy()
        if "apikey" in order_data_clean:
            del order_data_clean["apikey"]

        # Create pending order
        pending_order_id = create_pending_order(user_id, api_type, order_data_clean)

        if pending_order_id:
            logger.info(
                f"Order queued successfully: pending_order_id={pending_order_id}, user={user_id}, type={api_type}"
            )

            # The database row is authoritative. A notification failure must
            # not turn a committed queue operation into a false 500 response.
            try:
                socketio.start_background_task(
                    socketio.emit,
                    "pending_order_created",
                    {
                        "pending_order_id": pending_order_id,
                        "user_id": user_id,
                        "api_type": api_type,
                        "message": f"New {api_type} order queued for approval",
                    },
                )
            except Exception:
                logger.exception(
                    f"Pending order {pending_order_id} was queued, but its Socket.IO notification failed"
                )

            return (
                True,
                {
                    "status": "success",
                    "message": "Order queued for approval in Action Center",
                    "mode": "semi_auto",
                    "pending_order_id": pending_order_id,
                },
                200,
            )
        else:
            logger.error("Failed to create pending order")
            return False, {"status": "error", "message": "Failed to queue order"}, 500

    except Exception as e:
        logger.exception(f"Error queuing order: {e}")
        return False, {"status": "error", "message": f"Failed to queue order: {str(e)}"}, 500
