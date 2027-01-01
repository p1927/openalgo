import copy
import importlib
import threading
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple

from database.auth_db import get_auth_token_broker
from database.settings_db import get_analyze_mode, one_destination
from events import AnalyzerErrorEvent, PositionClosedEvent
from services.reduce_only_service import CloseAllGuard, add_leftover_stops, hedge_uncovered_by, shown_open
from utils.broker_backpressure import BrokerBusyError
from utils.event_bus import bus
from utils.freeze_slices import exit_report
from utils.logging import get_logger
from utils.sandbox_routing import has_own_paper_venue

# Initialize logger
logger = get_logger(__name__)

API_TYPE = "closeposition"

CLOSE_ALL_UNDER_WAY = (
    "A Close All is already under way for this account. Nothing was sent. "
    "Check your positions before pressing it again."
)
# Fork (Trade D743, D746): one live Close All in flight per account, this one or Scalping's. Two read the same
# book and each sends every exit. A press after the first returned but before the books moved is CloseAllGuard's
# (D751).
# ponytail: keyed by broker (one account per broker login) and held in this process (gunicorn has one worker),
# so a restart forgets what was sent.
_closing_all: dict[str, threading.Lock] = {}
# Scalping's Close Alls under way per broker. They share one claim: its monitor keeps them off each other's legs.
_scalping_closes: dict[str, int] = {}
_scalping_count = threading.Lock()


def claim_close_all(broker: str) -> "threading.Lock | None":
    """The lock of ``broker``'s one live Close All, taken, or None while another has it. Never waits."""
    under_way = _closing_all.setdefault(broker, threading.Lock())
    return under_way if under_way.acquire(blocking=False) else None  # nothing can land in between


@contextmanager
def scalping_close_all_claim(broker: str) -> Iterator[bool]:
    """Keep live Close All out while Scalping's runs. Yields False when live Close All has the account."""
    with _scalping_count:
        joined = _scalping_closes.get(broker, 0)
        is_ours = bool(joined) or claim_close_all(broker) is not None
        if is_ours:
            _scalping_closes[broker] = joined + 1
    try:
        yield is_ours
    finally:
        if is_ours:
            with _scalping_count:
                _scalping_closes[broker] -= 1
                if not _scalping_closes[broker]:
                    _closing_all[broker].release()


# Fork (Trade D859): one one-symbol exit of a position in flight per account. Each sizes itself from the position
# book, so a second one that runs before the first is answered sends the same quantity again and reverses it.
# The second is refused at once, never queued, and may be sent again as soon as the first has its answer.
# ponytail: in this process (one gunicorn worker), and only while the first is in flight. An exit sent after the
# first returned but before a lagging book shows it is not caught (item 2026-12-30-named-close-twice-before-book-moves).
_exiting: set[tuple[str, ...]] = set()
_exiting_lock = threading.Lock()
_scalping_sends: Counter[tuple[str, ...]] = Counter()  # Scalping's holds of those claims

EXIT_UNDER_WAY = (
    "An exit of {symbol} is already being sent. Nothing new was sent. "
    "Check your positions, and exit again if it is still open."
)


@contextmanager
def exit_claim(broker: str, symbol: str, exchange: str, product: str) -> Iterator[bool]:
    """Hold the one exit of a position in flight. Yields False while another has it. Never waits."""
    key = (broker, *(str(part or "").strip().upper() for part in (symbol, exchange, product)))
    with _exiting_lock:
        is_ours = key not in _exiting
        _exiting.add(key)
    try:
        yield is_ours
    finally:
        if is_ours:  # a failure, a timeout or a killed request never keeps the next one out
            with _exiting_lock:
                _exiting.discard(key)


@contextmanager
def scalping_exit_claim(broker: str, symbol: str, exchange: str, product: str) -> Iterator[bool]:
    """:func:`exit_claim` for Scalping's stop and Close, which may hold it together.

    Every other exit is refused meanwhile, and this yields False while one of them has it. Between
    themselves the monitor already sees that nothing is sent twice.
    """
    key = (broker, *(str(part or "").strip().upper() for part in (symbol, exchange, product)))
    with _exiting_lock:
        is_ours = bool(_scalping_sends[key]) or key not in _exiting
        if is_ours:
            _exiting.add(key)
            _scalping_sends[key] += 1
    try:
        yield is_ours
    finally:
        if is_ours:
            with _exiting_lock:
                _scalping_sends[key] -= 1
                if not _scalping_sends[key]:
                    del _scalping_sends[key]
                    _exiting.discard(key)


def emit_analyzer_error(request_data: dict[str, Any], error_message: str) -> dict[str, Any]:
    """
    Helper function to emit analyzer error events

    Args:
        request_data: Original request data
        error_message: Error message to emit

    Returns:
        Error response dictionary
    """
    error_response = {"mode": "analyze", "status": "error", "message": error_message}

    # Store complete request data without apikey
    analyzer_request = request_data.copy()
    if "apikey" in analyzer_request:
        del analyzer_request["apikey"]
    analyzer_request["api_type"] = API_TYPE

    bus.publish(AnalyzerErrorEvent(
        mode="analyze", api_type=API_TYPE,
        request_data=analyzer_request, response_data=error_response,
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


def _name_stops_after_failure(
    error: dict[str, Any], api_key: str | None, auth_token: str, broker: str, analyze: bool
) -> None:
    """A failed close all may have closed some positions first, so their stops are named too.

    Added to ``message``: it is what every caller shows for a failure (D696)."""
    found: dict[str, Any] = {}
    add_leftover_stops(found, api_key, auth_token, broker, analyze)
    if found:
        error["message"] = f"{str(error['message']).rstrip('.')}. {found['warning']}"


#: What the smart order answers when the position it was asked to close is not there.
_NOTHING_HELD = ("Positions Already Matched", "No action needed", "No OpenPosition Found")


def _close_one(
    position_data: dict[str, Any], auth_token: str, broker: str, original_data: dict[str, Any], analyze: bool
) -> tuple[bool, dict[str, Any], int]:
    """Fork (Trade D743): a live close that names a symbol closes only that position, through the smart order
    with position_size 0, as the UI's Exit does. The plugins' close_all_positions ignores the name."""
    symbol = position_data.get("symbol")
    exchange = position_data.get("exchange")
    product = position_data.get("product_type") or position_data.get("product")
    if not (symbol and exchange and product):
        return False, {
            "status": "error",
            "message": "Closing one position needs its symbol, exchange and product. Nothing was sent.",
        }, 400

    broker_module = import_broker_module(broker)
    if broker_module is not None and not hasattr(broker_module, "place_smartorder_api"):
        # Alpaca: no smart order, but its own close of one symbol.
        with exit_claim(broker, symbol, exchange, product) as is_ours:
            if not is_ours:
                return False, {"status": "error", "message": EXIT_UNDER_WAY.format(symbol=symbol)}, 409
            status, payload = broker_module.close_position(symbol, auth_token)
        if 200 <= status < 300:
            return True, {"status": "success", "message": f"Position close order placed for {symbol}"}, 200
        reason = payload.get("message") if isinstance(payload, dict) else payload
        return False, {"status": "error", "message": f"{symbol} was not closed: {reason}"}, status or 502

    from services.place_smart_order_service import place_smart_order_with_auth

    order_data = {
        "apikey": original_data.get("apikey", ""),
        "strategy": position_data.get("strategy") or "Close Position",
        "symbol": symbol,
        "exchange": exchange,
        "product": product,
        "action": "BUY",  # the smart order takes the side from the position
        "pricetype": "MARKET",
        "quantity": "0",
        "position_size": "0",
        "price": "0",
        "trigger_price": "0",
        "disclosed_quantity": "0",
    }
    success, response, status_code = place_smart_order_with_auth(
        order_data, auth_token, broker, original_data
    )
    message = str(response.get("message", ""))
    if any(text in message for text in _NOTHING_HELD):  # a plugin may answer it as an error
        # A holding type the broker has and OpenAlgo shows under another name (MTF, BTST) matches no close.
        if shown_open(symbol, exchange, product, original_data.get("apikey"), auth_token, broker, analyze):
            return False, {
                "status": "error",
                "message": (
                    f"Nothing was sent: your positions show it open ({symbol}, {product}), but OpenAlgo "
                    "cannot close this kind of holding on its own. Close it in your broker's app."
                ),
            }, 409
        return False, {
            "status": "error",
            "message": f"No open {product} position in {symbol} was found: nothing was closed.",
        }, 409
    return success, response, status_code


def close_position_with_auth(
    position_data: dict[str, Any], auth_token: str, broker: str, original_data: dict[str, Any]
) -> tuple[bool, dict[str, Any], int]:
    """
    Close all positions using provided auth token.

    Args:
        position_data: Position data
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    position_request_data = copy.deepcopy(original_data)
    if "apikey" in position_request_data:
        position_request_data.pop("apikey", None)

    # Alpaca US: analyze mode means its own paper account, not the sandbox
    analyze = get_analyze_mode()

    # A close of one position does not sell the long that covers a held short (D723, D743).
    if position_data.get("symbol"):
        held = hedge_uncovered_by(
            position_data["symbol"],
            position_data.get("exchange"),
            position_data.get("product_type") or position_data.get("product"),
            original_data.get("apikey"), auth_token, broker, analyze,
        )
        if held:
            return False, {"status": "error", "message": held}, 409

    # If in analyze mode, route to sandbox for real position closing
    if analyze and not has_own_paper_venue(broker):
        from services.sandbox_service import sandbox_close_position

        api_key = original_data.get("apikey")
        if not api_key:
            return (
                False,
                {
                    "status": "error",
                    "message": "API key required for sandbox mode",
                    "mode": "analyze",
                },
                400,
            )

        # Convert position_data format if needed
        close_data = {
            "symbol": position_data.get("symbol"),
            "exchange": position_data.get("exchange"),
            "product": position_data.get("product_type") or position_data.get("product"),
        }

        success, response, status_code = sandbox_close_position(close_data, api_key, original_data)
        if success:
            add_leftover_stops(
                response,
                api_key,
                auth_token,
                broker,
                True,
                close_data["symbol"],
                close_data["exchange"],
                close_data["product"],
            )
        elif "failed_closures" in response:  # a close all that closed some and not others
            _name_stops_after_failure(response, api_key, auth_token, broker, True)

        position_request_data["api_type"] = API_TYPE
        bus.publish(PositionClosedEvent(
            mode="analyze", api_type=API_TYPE,
            symbol=position_data.get("symbol", ""),
            exchange=position_data.get("exchange", ""),
            product=position_data.get("product_type", "") or position_data.get("product", ""),
            message=response.get("message", ""),
            request_data=position_request_data,
            response_data=response,
            api_key=api_key,
        ))

        return success, response, status_code

    # On the branch that picks the live pipe, so a toggle after the caller's check cannot reach the broker (D582).
    if position_data.get("require_analyze") and not analyze:
        return False, {"status": "error", "message": "Order mode is now LIVE; this close-all was sent as paper. Nothing was sent."}, 409

    if any(position_data.get(key) for key in ("symbol", "exchange", "product", "product_type")):
        return _close_one(position_data, auth_token, broker, original_data, analyze)

    broker_module = import_broker_module(broker)
    if broker_module is None:
        error_response = {"status": "error", "message": "Broker-specific module not found"}
        bus.publish(PositionClosedEvent(
            mode="live", api_type=API_TYPE,
            symbol=position_data.get("symbol", ""), exchange=position_data.get("exchange", ""),
            product=position_data.get("product_type", "") or position_data.get("product", ""),
            orderid="", message="Broker-specific module not found",
            request_data=position_request_data, response_data=error_response,
            api_key=original_data.get("apikey", ""),
        ))
        return False, error_response, 404

    under_way = claim_close_all(broker)
    if under_way is None:
        error_response = {"status": "error", "message": CLOSE_ALL_UNDER_WAY}
        bus.publish(PositionClosedEvent(
            mode="live", api_type=API_TYPE, symbol="", exchange="", product="", orderid="",
            message=CLOSE_ALL_UNDER_WAY, request_data=position_request_data,
            response_data=error_response, api_key=original_data.get("apikey", ""),
        ))
        return False, error_response, 409

    try:
        # Use the dynamically imported module's function to close all positions
        api_key = position_data.get("apikey", "")
        try:
            guard = CloseAllGuard(broker, original_data.get("apikey"), auth_token, analyze)
            with exit_report(guard) as not_closed:
                response_code, status_code = broker_module.close_all_positions(api_key, auth_token)
        finally:  # an error, a timeout or a killed request never keeps the next one out
            under_way.release()
        # Many plugins report success over a refused or partly sent square-off.
        if (not_closed and status_code == 200) or guard.held_back:
            if status_code == 200:
                status_code = 409 if guard.held_back else 500
            not_closed = [*not_closed, *guard.notes]
            response_code = {
                "message": f"Not every position was closed. {'; '.join(not_closed)}. Check your positions."
            }
    except BrokerBusyError as e:
        # Refused before it was sent: the broker's request queue was longer
        # than a caller may wait under the gthread worker. Never raised under
        # eventlet or the development server.
        logger.warning(f"Close positions not sent, broker busy: {e}")
        error_response = {"status": "error", "message": str(e)}
        bus.publish(
            PositionClosedEvent(
                mode="live",
                api_type=API_TYPE,
                symbol=position_data.get("symbol", ""),
                exchange=position_data.get("exchange", ""),
                product=position_data.get("product_type", "") or position_data.get("product", ""),
                orderid="",
                message=str(e),
                request_data=position_request_data,
                response_data=error_response,
                api_key=original_data.get("apikey", ""),
            )
        )
        return False, error_response, 429
    except Exception as e:
        logger.exception(f"Error in broker_module.close_all_positions: {e}")
        error_response = {
            "status": "error",
            "message": "Failed to close positions due to internal error",
        }
        _name_stops_after_failure(
            error_response, original_data.get("apikey"), auth_token, broker, analyze
        )
        bus.publish(PositionClosedEvent(
            mode="live", api_type=API_TYPE,
            symbol=position_data.get("symbol", ""), exchange=position_data.get("exchange", ""),
            product=position_data.get("product_type", "") or position_data.get("product", ""),
            orderid="", message="Failed to close positions due to internal error",
            request_data=position_request_data, response_data=error_response,
            api_key=original_data.get("apikey", ""),
        ))
        return False, error_response, 500

    if status_code == 200:
        response_data = {"status": "success", "message": "All Open Positions Squared Off"}
        # The plugins flatten the whole account, whatever position_data names.
        add_leftover_stops(response_data, original_data.get("apikey"), auth_token, broker, analyze)
        bus.publish(PositionClosedEvent(
            mode="live", api_type=API_TYPE,
            symbol=position_data.get("symbol", ""), exchange=position_data.get("exchange", ""),
            product=position_data.get("product_type", "") or position_data.get("product", ""),
            orderid="", message="All Open Positions Squared Off",
            request_data=position_request_data, response_data=response_data,
            api_key=original_data.get("apikey", ""),
        ))
        return True, response_data, 200
    else:
        message = (
            response_code.get("message", "Failed to close positions")
            if isinstance(response_code, dict)
            else "Failed to close positions"
        )
        error_response = {"status": "error", "message": message}
        _name_stops_after_failure(
            error_response, original_data.get("apikey"), auth_token, broker, analyze
        )
        bus.publish(PositionClosedEvent(
            mode="live", api_type=API_TYPE,
            symbol=position_data.get("symbol", ""), exchange=position_data.get("exchange", ""),
            product=position_data.get("product_type", "") or position_data.get("product", ""),
            orderid="", message=message,
            request_data=position_request_data, response_data=error_response,
            api_key=original_data.get("apikey", ""),
        ))
        return False, error_response, status_code


@one_destination
def close_position(
    position_data: dict[str, Any] = None,
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Close all open positions.
    Supports both API-based authentication and direct internal calls.

    Args:
        position_data: Position data (optional, may contain additional parameters)
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    if position_data is None:
        position_data = {}

    original_data = copy.deepcopy(position_data)
    if api_key:
        original_data["apikey"] = api_key

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        # Check if user is in semi-auto mode (closeposition is blocked in semi-auto)
        # BUT allow execution in analyze/sandbox mode (sandbox trading should always work)
        from services.order_router_service import refuse_unless_auto

        # Check analyze mode first - if in analyze mode, allow execution
        if not get_analyze_mode():

            def publish_refusal(error_response: dict[str, Any]) -> None:
                position_request_data = copy.deepcopy(original_data)
                position_request_data.pop("apikey", None)
                bus.publish(PositionClosedEvent(
                    mode="live", api_type=API_TYPE,
                    symbol=position_data.get("symbol", ""), exchange=position_data.get("exchange", ""),
                    product=position_data.get("product_type", "") or position_data.get("product", ""),
                    orderid="", message=error_response["message"],
                    request_data=position_request_data, response_data=error_response,
                    api_key=api_key,
                ))

            refused = refuse_unless_auto(
                api_key,
                API_TYPE,
                "Close position operation is not allowed in Semi-Auto mode. Please switch to Auto mode to close positions.",
                publish_refusal,
            )
            if refused is not None:
                return refused

        # Add API key to position data
        position_data["apikey"] = api_key

        AUTH_TOKEN, broker_name = get_auth_token_broker(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        return close_position_with_auth(position_data, AUTH_TOKEN, broker_name, original_data)

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return close_position_with_auth(position_data, auth_token, broker, original_data)

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400
