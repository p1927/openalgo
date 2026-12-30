import copy
import importlib
from contextlib import AbstractContextManager, nullcontext
from typing import Any

from database.auth_db import get_auth_token_broker
from database.settings_db import get_analyze_mode
from events import (
    AnalyzerErrorEvent,
    OrderFailedEvent,
    OrderPlacedEvent,
    SmartOrderNoActionEvent,
)
from services.close_position_service import EXIT_UNDER_WAY, exit_claim
from utils.broker_backpressure import BrokerBusyError
from utils.constants import (
    REQUIRED_SMART_ORDER_FIELDS,
    VALID_ACTIONS,
    VALID_EXCHANGES,
    VALID_PRICE_TYPES,
    VALID_PRODUCT_TYPES,
)
from utils.event_bus import bus
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, watch_for_unanswered_writes
from utils.logging import get_logger
from utils.order_outcome import (
    MAY_BE_PLACED,
    refusal_reason,
    refused_reply,
    unclear_reply,
)
from utils.sandbox_routing import has_own_paper_venue

# Initialize logger
logger = get_logger(__name__)



def emit_analyzer_error(request_data: dict[str, Any], error_message: str) -> dict[str, Any]:
    """Publish an analyzer error event and return the error response dict."""
    error_response = {"mode": "analyze", "status": "error", "message": error_message}

    analyzer_request = request_data.copy()
    if "apikey" in analyzer_request:
        del analyzer_request["apikey"]
    analyzer_request["api_type"] = "placesmartorder"

    bus.publish(AnalyzerErrorEvent(
        mode="analyze",
        api_type="placesmartorder",
        request_data=analyzer_request,
        response_data=error_response,
        error_message=error_message,
    ))

    return error_response


def import_broker_module(broker_name: str) -> Any | None:
    """
    Dynamically import the broker-specific order API module.

    Args:
        broker_name: Name of the broker

    Returns:
        The imported module or None if import fails
    """
    try:
        module_path = f"broker.{broker_name}.api.order_api"
        broker_module = importlib.import_module(module_path)
        return broker_module
    except ImportError as error:
        logger.error(f"Error importing broker module '{module_path}': {error}")
        return None


def validate_smart_order(order_data: dict[str, Any]) -> tuple[bool, str | None]:
    """
    Validate smart order data

    Args:
        order_data: Order data to validate

    Returns:
        Tuple containing:
        - Success status (bool)
        - Error message (str) or None if validation succeeded
    """
    # Check for missing mandatory fields
    missing_fields = [field for field in REQUIRED_SMART_ORDER_FIELDS if field not in order_data]
    if missing_fields:
        return False, f"Missing mandatory field(s): {', '.join(missing_fields)}"

    # Validate exchange
    if "exchange" in order_data and order_data["exchange"] not in VALID_EXCHANGES:
        return False, f"Invalid exchange. Must be one of: {', '.join(VALID_EXCHANGES)}"

    # Convert action to uppercase and validate
    if "action" in order_data:
        order_data["action"] = order_data["action"].upper()
        if order_data["action"] not in VALID_ACTIONS:
            return (
                False,
                f"Invalid action. Must be one of: {', '.join(VALID_ACTIONS)} (case insensitive)",
            )

    # Validate price type if provided
    if "pricetype" in order_data and order_data["pricetype"] not in VALID_PRICE_TYPES:
        return False, f"Invalid price type. Must be one of: {', '.join(VALID_PRICE_TYPES)}"

    # Validate product type if provided
    if "product" in order_data and order_data["product"] not in VALID_PRODUCT_TYPES:
        return False, f"Invalid product type. Must be one of: {', '.join(VALID_PRODUCT_TYPES)}"

    return True, None


def _name_leftovers(response, order_data, api_key, auth_token, broker, analyze) -> None:
    """Name what rests on a position this smart order closed or made smaller (D696)."""
    try:
        target = float(order_data.get("position_size"))
    except (TypeError, ValueError):
        return
    action = str(response.get("action") or order_data.get("action") or "").upper()
    partial = {}
    if target:
        side = "SELL" if target > 0 else "BUY"
        # ponytail: a live reply does not say which way it traded, so the request's action
        # stands for it: an order that grew the position reads no books.
        if action != side:
            return
        partial = {"side": side, "remaining": abs(target)}

    from services.reduce_only_service import add_leftover_stops

    add_leftover_stops(
        response,
        api_key,
        auth_token,
        broker,
        analyze,
        order_data.get("symbol", ""),
        order_data.get("exchange", ""),
        order_data.get("product", ""),
        **partial,
    )


def _name_after_partial(response, order_data, api_key, auth_token, broker, analyze) -> None:
    from services.reduce_only_service import name_stops_after_partial

    name_stops_after_partial(response, api_key, auth_token, broker, analyze, order_data)


def _claim_exit(order_data: dict[str, Any], broker: str) -> AbstractContextManager[bool]:
    """The one-exit claim for a smart order that only closes (no size of its own), else nothing to claim."""
    try:
        only_closes = not float(order_data.get("position_size")) and not float(order_data.get("quantity"))
    except (TypeError, ValueError):
        only_closes = False
    if not only_closes:
        return nullcontext(True)
    return exit_claim(
        broker, order_data.get("symbol"), order_data.get("exchange"), order_data.get("product")
    )


def place_smart_order_with_auth(
    order_data: dict[str, Any],
    auth_token: str,
    broker: str,
    original_data: dict[str, Any],
) -> tuple[bool, dict[str, Any], int]:
    """
    Place a smart order using provided auth token.

    Args:
        order_data: Smart order data
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    order_request_data = copy.deepcopy(original_data)
    if "apikey" in order_request_data:
        order_request_data.pop("apikey", None)

    api_key = original_data.get("apikey", "")

    # Validate order data
    is_valid, error_message = validate_smart_order(order_data)
    if not is_valid:
        if get_analyze_mode():
            return False, emit_analyzer_error(original_data, error_message), 400
        error_response = {"status": "error", "message": error_message}
        bus.publish(OrderFailedEvent(
            mode="live", api_type="placesmartorder",
            request_data=order_request_data, response_data=error_response,
            error_message=error_message,
        ))
        return False, error_response, 400

    # If in analyze mode, route to sandbox for sandbox trading
    analyze = get_analyze_mode()
    if analyze and not has_own_paper_venue(broker):
        from services.sandbox_service import sandbox_place_smart_order

        if not api_key:
            return (
                False,
                emit_analyzer_error(original_data, "API key required for sandbox mode"),
                400,
            )

        success, response_data, status_code = sandbox_place_smart_order(
            order_data, api_key, original_data
        )

        analyzer_request = order_request_data.copy()
        analyzer_request["api_type"] = "placesmartorder"

        # Check if this is a no-action case
        no_action = (
            response_data.get("status") == "success"
            and "No action" in response_data.get("message", "")
            or "Already Matched" in response_data.get("message", "")
        )

        if no_action:
            bus.publish(SmartOrderNoActionEvent(
                mode="analyze", api_type="placesmartorder",
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                message=response_data.get("message", ""),
                request_data=analyzer_request, response_data=response_data,
                api_key=api_key,
            ))
        else:
            bus.publish(OrderPlacedEvent(
                mode="analyze", api_type="placesmartorder",
                strategy=order_data.get("strategy", ""),
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                action=response_data.get("action") or order_data.get("action", ""),
                quantity=int(response_data.get("quantity", order_data.get("quantity", 0))),
                pricetype=order_data.get("pricetype", ""),
                product=order_data.get("product", ""),
                orderid=response_data.get("orderid", ""),
                request_data=analyzer_request, response_data=response_data,
                api_key=api_key,
            ))
            if success:
                _name_leftovers(response_data, order_data, api_key, auth_token, broker, analyze)
        _name_after_partial(response_data, order_data, api_key, auth_token, broker, analyze)

        return success, response_data, status_code

    # On the branch that picks the live pipe, so a toggle after the caller's check cannot turn a
    # paper order into a real one.
    if order_data.get("require_analyze") and not analyze:
        return False, {"status": "error", "message": "Order mode is now LIVE; this order was sent as paper. Nothing was sent."}, 409

    # Live Mode - Proceed with actual order placement
    broker_module = import_broker_module(broker)
    if broker_module is None:
        error_response = {"status": "error", "message": "Broker-specific module not found"}
        bus.publish(OrderFailedEvent(
            mode="live", api_type="placesmartorder",
            request_data=order_request_data, response_data=error_response,
            api_key=api_key, error_message="Broker-specific module not found",
        ))
        return False, error_response, 404

    unanswered: list[str] = []
    try:
        with _claim_exit(order_data, broker) as is_ours:
            if not is_ours:
                error_response = {
                    "status": "error",
                    "message": EXIT_UNDER_WAY.format(symbol=order_data.get("symbol", "")),
                }
                bus.publish(OrderFailedEvent(
                    mode="live", api_type="placesmartorder",
                    request_data=order_request_data, response_data=error_response,
                    api_key=api_key, error_message=error_response["message"],
                ))
                return False, error_response, 409
            with watch_for_unanswered_writes() as unanswered:
                res, response_data, order_id = broker_module.place_smartorder_api(
                    order_data, auth_token
                )

        # Handle case where position size matches current position
        if (
            res is None
            and response_data.get("status") == "success"
            and "No action needed" in response_data.get("message", "")
        ):
            order_response_data = {
                "status": "success",
                "message": "Positions Already Matched. No Action needed.",
            }
            bus.publish(SmartOrderNoActionEvent(
                mode="live", api_type="placesmartorder",
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                message=" Positions Already Matched. No Action needed.",
                request_data=order_request_data, response_data=order_response_data,
                api_key=api_key,
            ))
            return True, order_response_data, 200

        refused = refused_reply(response_data, order_id)

        # Log successful order immediately after placement
        if res and res.status == 200 and not refused:
            order_response_data = {"status": "success", "orderid": order_id}
            if "orderids" in response_data:  # an exit sent in freeze-quantity slices
                order_response_data["orderids"] = response_data["orderids"]
            bus.publish(OrderPlacedEvent(
                mode="live", api_type="placesmartorder",
                strategy=order_data.get("strategy", ""),
                symbol=order_data.get("symbol", ""),
                exchange=order_data.get("exchange", ""),
                action=order_data.get("action", ""),
                quantity=int(order_data.get("quantity", 0)),
                pricetype=order_data.get("pricetype", ""),
                product=order_data.get("product", ""),
                orderid=str(order_id),
                request_data=order_request_data, response_data=order_response_data,
                api_key=api_key,
            ))

    except BrokerBusyError as e:
        # Refused before it was sent: the broker's request queue was longer
        # than a caller may wait under the gthread worker. Never raised under
        # eventlet or the development server.
        logger.warning(f"Smart order not sent, broker busy: {e}")
        error_response = {"status": "error", "message": str(e)}
        bus.publish(
            OrderFailedEvent(
                mode="live",
                api_type="placesmartorder",
                request_data=order_request_data,
                response_data=error_response,
                api_key=api_key,
                error_message=str(e),
            )
        )
        return False, error_response, 429
    except Exception as e:
        logger.exception(f"Error in broker_module.place_smartorder_api: {e}")
        error_response = {
            "status": "error",
            "message": UNANSWERED_ORDER_MESSAGE
            if unanswered
            else "Failed to place smart order due to internal error",
        }
        bus.publish(OrderFailedEvent(
            mode="live", api_type="placesmartorder",
            request_data=order_request_data, response_data=error_response,
            api_key=api_key, error_message=str(e),
        ))
        return False, error_response, 502 if unanswered else 500

    if res and res.status == 200 and not refused:
        _name_leftovers(order_response_data, order_data, api_key, auth_token, broker, analyze)
        return True, order_response_data, 200
    else:
        message = refusal_reason(response_data) or "Failed to place smart order"
        # A partly sent exit already says what went and what may have; that must not be replaced.
        partial = {
            key: response_data[key]
            for key in ("closed_quantity", "orderids")
            if isinstance(response_data, dict) and key in response_data
        }
        unclear = refused and getattr(res, "status", None) == 200 and unclear_reply(response_data)
        if unanswered and not partial:
            message = UNANSWERED_ORDER_MESSAGE
        elif unclear and not partial:
            message = f"{message.rstrip('.')}. {MAY_BE_PLACED}"
        error_response = {"status": "error", "message": message, **partial}
        _name_after_partial(error_response, order_data, api_key, auth_token, broker, analyze)
        message = error_response["message"]
        bus.publish(OrderFailedEvent(
            mode="live", api_type="placesmartorder",
            request_data=order_request_data, response_data=error_response,
            api_key=api_key, error_message=message,
        ))
        status_code = res.status if res and hasattr(res, "status") else 500
        if unanswered or unclear:
            status_code = 502
        elif refused and status_code == 200:
            status_code = 400
        return False, error_response, status_code


def place_smart_order(
    order_data: dict[str, Any],
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Place a smart order.
    Supports both API-based authentication and direct internal calls.

    Args:
        order_data: Smart order data
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    original_data = copy.deepcopy(order_data)
    if api_key:
        original_data["apikey"] = api_key

    # Add API key to order data if provided (needed for validation)
    if api_key:
        order_data["apikey"] = api_key

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        # Check if order should be routed to Action Center (semi-auto mode)
        from services.order_router_service import hold_for_approval

        held = hold_for_approval(api_key, original_data, "smartorder")
        if held is not None:
            return held

        AUTH_TOKEN, broker_name = get_auth_token_broker(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        return place_smart_order_with_auth(
            order_data, AUTH_TOKEN, broker_name, original_data
        )

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return place_smart_order_with_auth(
            order_data, auth_token, broker, original_data
        )

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400
