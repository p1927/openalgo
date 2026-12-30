import contextlib
import csv
import functools
import io
import json
import os
import re
from importlib import import_module

from flask import Blueprint, Response, jsonify, redirect, render_template, request, session, url_for
from marshmallow import ValidationError

from database.action_center_db import PendingOrder
from database.auth_db import (
    ApiKeyUnreadable,
    get_api_key_for_tradingview,
    get_auth_token,
    get_auth_token_broker,
)
from database.settings_db import analyze_mode_pinned, get_analyze_mode, paper_trading
from database.strategy_book_db import LIVE, SANDBOX, BookMode, StrategyBookUnavailable
from database.strategy_book_undecided import settle_undecided
from limiter import limiter
from restx_api.idempotency_key import idempotent, session_owner
from restx_api.schemas import ModifyGTTOrderSchema
from services.basket_order_service import _DERIVATIVE_EXCHANGES, hedge_filled
from services.close_position_service import EXIT_UNDER_WAY, exit_claim
from services.holdings_service import get_holdings
from services.orderbook_service import get_orderbook
from services.pending_order_expiry import expire_if_due
from services.pending_order_expiry import underlying as _underlying
from services.pending_order_hedge import derivative_legs as _derivative_legs
from services.pending_order_hedge import keeps_lost_hedge, lost_hedge
from services.place_smart_order_service import place_smart_order
from services.position_strategies_service import strategy_positions
from services.positionbook_service import get_positionbook
from services.tradebook_service import get_tradebook
from utils import runtime
from utils.freeze_slices import partly_sent, unanswered_message
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, watch_for_unanswered_writes
from utils.latency_monitor import track_latency
from utils.logging import get_logger
from utils.order_outcome import leg_accepted
from utils.order_status import normalise_book_rows
from utils.position_read import says_no_positions
from utils.session import check_session_validity

logger = get_logger(__name__)

# Use existing rate limits from .env
API_RATE_LIMIT = os.getenv("API_RATE_LIMIT", "50 per second")

# Define the blueprint
orders_bp = Blueprint("orders_bp", __name__, url_prefix="/")


@orders_bp.errorhandler(429)
def ratelimit_handler(e):
    """Handle rate limit exceeded errors"""
    return jsonify(
        {"status": "error", "message": "Rate limit exceeded. Please try again later."}
    ), 429


def dynamic_import(broker, module_name, function_names):
    module_functions = {}
    try:
        # Import the module based on the broker name
        module = import_module(f"broker.{broker}.{module_name}")
        for name in function_names:
            module_functions[name] = getattr(module, name)
        return module_functions
    except (ImportError, AttributeError) as e:
        logger.error(
            f"Error importing functions {function_names} from {module_name} for broker {broker}: {e}"
        )

        return None


def generate_orderbook_csv(order_data):
    """Generate CSV file from orderbook data"""
    output = io.StringIO()
    writer = csv.writer(output)

    # Write headers matching the terminal display
    headers = [
        "Trading Symbol",
        "Exchange",
        "Transaction Type",
        "Quantity",
        "Price",
        "Trigger Price",
        "Order Type",
        "Product Type",
        "Order ID",
        "Status",
        "Time",
    ]
    writer.writerow(headers)

    # Write data in the same order as the headers
    for order in order_data:
        row = [
            order.get("symbol", ""),
            order.get("exchange", ""),
            order.get("action", ""),
            order.get("quantity", ""),
            order.get("price", ""),
            order.get("trigger_price", ""),
            order.get("pricetype", ""),
            order.get("product", ""),
            order.get("orderid", ""),
            order.get("order_status", ""),
            order.get("broker_timestamp") or order.get("timestamp", ""),
        ]
        writer.writerow(row)

    return output.getvalue()


def generate_tradebook_csv(trade_data):
    """Generate CSV file from tradebook data"""
    output = io.StringIO()
    writer = csv.writer(output)

    # Write headers
    headers = [
        "Trading Symbol",
        "Exchange",
        "Product Type",
        "Transaction Type",
        "Fill Size",
        "Fill Price",
        "Trade Value",
        "Order ID",
        "Fill Time",
    ]
    writer.writerow(headers)

    # Write data
    for trade in trade_data:
        row = [
            trade.get("symbol", ""),
            trade.get("exchange", ""),
            trade.get("product", ""),
            trade.get("action", ""),
            trade.get("quantity", ""),
            trade.get("average_price", ""),
            trade.get("trade_value", ""),
            trade.get("orderid", ""),
            trade.get("broker_timestamp") or trade.get("timestamp", ""),
        ]
        writer.writerow(row)

    return output.getvalue()


def generate_positions_csv(positions_data):
    """Generate CSV file from positions data"""
    output = io.StringIO()
    writer = csv.writer(output)

    # Write headers - updated to match terminal output exactly
    headers = ["Symbol", "Exchange", "Product Type", "Net Qty", "Avg Price", "LTP", "P&L"]
    writer.writerow(headers)

    # Write data
    for position in positions_data:
        row = [
            position.get("symbol", ""),
            position.get("exchange", ""),
            position.get("product", ""),
            position.get("quantity", ""),
            position.get("average_price", ""),
            position.get("ltp", ""),
            position.get("pnl", ""),
        ]
        writer.writerow(row)

    return output.getvalue()


@orders_bp.route("/orderbook")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def orderbook():
    login_username = session["user"]
    auth_token = get_auth_token(login_username)

    if auth_token is None:
        logger.warning(f"No auth token found for user {login_username}")
        return redirect(url_for("auth.logout"))

    broker = session.get("broker")
    if not broker:
        logger.error("Broker not set in session")
        return "Broker not set in session", 400

    # Check if in analyze mode and route accordingly
    if get_analyze_mode():
        # Get API key for sandbox mode
        api_key = get_api_key_for_tradingview(login_username)
        if api_key:
            success, response, status_code = get_orderbook(api_key=api_key)
        else:
            logger.error("No API key found for analyze mode")
            return "API key required for analyze mode", 400
    else:
        # Use live broker
        success, response, status_code = get_orderbook(auth_token=auth_token, broker=broker)

    if not success:
        logger.error(f"Failed to get orderbook data: {response.get('message', 'Unknown error')}")
        if status_code == 404:
            return "Failed to import broker module", 500
        return redirect(url_for("auth.logout"))

    data = response.get("data", {})
    order_data = data.get("orders", [])
    order_stats = data.get("statistics", {})

    return render_template("orderbook.html", order_data=order_data, order_stats=order_stats)


@orders_bp.route("/tradebook")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def tradebook():
    login_username = session["user"]
    auth_token = get_auth_token(login_username)

    if auth_token is None:
        logger.warning(f"No auth token found for user {login_username}")
        return redirect(url_for("auth.logout"))

    broker = session.get("broker")
    if not broker:
        logger.error("Broker not set in session")
        return "Broker not set in session", 400

    # Check if in analyze mode and route accordingly
    if get_analyze_mode():
        # Get API key for sandbox mode
        api_key = get_api_key_for_tradingview(login_username)
        if api_key:
            success, response, status_code = get_tradebook(api_key=api_key)
        else:
            logger.error("No API key found for analyze mode")
            return "API key required for analyze mode", 400
    else:
        # Use live broker
        success, response, status_code = get_tradebook(auth_token=auth_token, broker=broker)

    if not success:
        logger.error(f"Failed to get tradebook data: {response.get('message', 'Unknown error')}")
        if status_code == 404:
            return "Failed to import broker module", 500
        return redirect(url_for("auth.logout"))

    tradebook_data = response.get("data", [])

    return render_template("tradebook.html", tradebook_data=tradebook_data)


@orders_bp.route("/positions")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def positions():
    login_username = session["user"]
    auth_token = get_auth_token(login_username)

    if auth_token is None:
        logger.warning(f"No auth token found for user {login_username}")
        return redirect(url_for("auth.logout"))

    broker = session.get("broker")
    if not broker:
        logger.error("Broker not set in session")
        return "Broker not set in session", 400

    # Check if in analyze mode and route accordingly
    if get_analyze_mode():
        # Get API key for sandbox mode
        api_key = get_api_key_for_tradingview(login_username)
        if api_key:
            success, response, status_code = get_positionbook(api_key=api_key)
        else:
            logger.error("No API key found for analyze mode")
            return "API key required for analyze mode", 400
    else:
        # Use live broker
        success, response, status_code = get_positionbook(auth_token=auth_token, broker=broker)

    if not success:
        logger.error(f"Failed to get positions data: {response.get('message', 'Unknown error')}")
        if status_code == 404:
            return "Failed to import broker module", 500
        return redirect(url_for("auth.logout"))

    positions_data = response.get("data", [])

    return render_template("positions.html", positions_data=positions_data)


_BOOK_MODES: dict[str, BookMode] = {"live": LIVE, "sandbox": SANDBOX}
_NO_MODE = {"status": "error", "message": "Choose Live or Sandbox."}


def _mode_named(name: object) -> BookMode | None:
    return _BOOK_MODES.get(name) if isinstance(name, str) else None


def _refuse_other_mode(
    data: object, in_sandbox: bool, nothing: str = "Nothing was closed."
) -> tuple[Response, int] | None:
    """The refusal of an action asked for in one mode while OpenAlgo is in the other.

    A request that names no ``mode`` is for whichever mode OpenAlgo is in.
    """
    if not isinstance(data, dict) or "mode" not in data:
        return None
    asked = _mode_named(data["mode"])
    if asked is None:
        return jsonify(_NO_MODE), 400
    current = SANDBOX if in_sandbox else LIVE
    if asked == current:
        return None
    label = "Sandbox" if in_sandbox else "Live"
    message = f"OpenAlgo is now in {label} mode. {nothing}"
    refusal = {
        "status": "error",
        "code": "mode_changed",
        "mode": current,
        "message": message,
    }
    return jsonify(refusal), 409


def in_the_screens_mode(*, pin: bool = True):
    """Refuse (409) an action whose screen showed the other mode than OpenAlgo is in.

    Trade: a tab still saying Analyze must not cancel, change or arm anything at the broker.
    ``pin`` holds the checked mode for the whole request (D729); a view that must see a switch
    happen under it (Scalping's closes) passes False. Goes under ``@idempotent``.
    """

    def guard(view):
        @functools.wraps(view)
        def held(*args, **kwargs):
            in_sandbox = bool(get_analyze_mode())
            refusal = _refuse_other_mode(
                request.get_json(silent=True), in_sandbox, "Nothing was changed."
            )
            if refusal is not None:
                return refusal
            with analyze_mode_pinned(in_sandbox) if pin else contextlib.nullcontext():
                return view(*args, **kwargs)

        return held

    return guard


@orders_bp.route("/positions/strategies")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def position_strategies() -> tuple[Response, int]:
    """Which strategy holds each position in one mode."""
    mode = _mode_named(request.args.get("mode"))
    if mode is None:
        return jsonify(_NO_MODE), 400
    try:
        held = strategy_positions(session["user"], mode, session.get("broker"))
    except StrategyBookUnavailable:
        message = (
            "OpenAlgo could not read which strategy holds each position. "
            "The positions themselves are not affected. Try again in a moment."
        )
        return jsonify({"status": "error", "message": message}), 503
    return jsonify({"status": "success", "mode": mode, **held}), 200


@orders_bp.route("/positions/strategies/undecided", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def settle_undecided_positions() -> tuple[Response, int]:
    """Record whether a strategy's positions from before the modes were kept apart were Live."""
    data = request.get_json(silent=True)
    strategy = data.get("strategy") if isinstance(data, dict) else None
    if not isinstance(strategy, str) or not strategy:
        return jsonify({"status": "error", "message": "Choose a strategy."}), 400
    mode = _mode_named(data.get("mode"))
    if mode is None:
        return jsonify(_NO_MODE), 400
    try:
        settled = settle_undecided(strategy, mode, session["user"])
    except Exception:
        logger.exception("Could not settle a strategy's undecided positions")
        message = "OpenAlgo could not save your answer. Nothing was changed. Try again in a moment."
        return jsonify({"status": "error", "message": message}), 503
    return jsonify({"status": "success", "settled": settled}), 200


@orders_bp.route("/holdings")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def holdings():
    login_username = session["user"]
    auth_token = get_auth_token(login_username)

    if auth_token is None:
        logger.warning(f"No auth token found for user {login_username}")
        return redirect(url_for("auth.logout"))

    broker = session.get("broker")
    if not broker:
        logger.error("Broker not set in session")
        return "Broker not set in session", 400

    # Check if in analyze mode and route accordingly
    if get_analyze_mode():
        # Get API key for sandbox mode
        api_key = get_api_key_for_tradingview(login_username)
        if api_key:
            success, response, status_code = get_holdings(api_key=api_key)
        else:
            logger.error("No API key found for analyze mode")
            return "API key required for analyze mode", 400
    else:
        # Use live broker
        success, response, status_code = get_holdings(auth_token=auth_token, broker=broker)

    if not success:
        logger.error(f"Failed to get holdings data: {response.get('message', 'Unknown error')}")
        if status_code == 404:
            return "Failed to import broker module", 500
        return redirect(url_for("auth.logout"))

    data = response.get("data", {})
    holdings_data = data.get("holdings", [])
    portfolio_stats = data.get("statistics", {})

    return render_template(
        "holdings.html", holdings_data=holdings_data, portfolio_stats=portfolio_stats
    )


@orders_bp.route("/orderbook/export")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def export_orderbook():
    try:
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker = session.get("broker")

        if auth_token is None:
            logger.warning(f"No auth token found for user {login_username}")
            return redirect(url_for("auth.logout"))

        # Check if in analyze mode and route accordingly
        if get_analyze_mode():
            # Get API key for sandbox mode
            api_key = get_api_key_for_tradingview(login_username)
            if api_key:
                success, response, status_code = get_orderbook(api_key=api_key)
                if not success:
                    logger.error("Failed to get orderbook data in analyze mode")
                    return "Error getting orderbook data", 500
                data = response.get("data", {})
                order_data = data.get("orders", [])
            else:
                logger.error("No API key found for analyze mode")
                return "API key required for analyze mode", 400
        else:
            # Use live broker
            if not broker:
                logger.error("Broker not set in session")
                return "Broker not set in session", 400

            api_funcs = dynamic_import(broker, "api.order_api", ["get_order_book"])
            mapping_funcs = dynamic_import(
                broker, "mapping.order_data", ["map_order_data", "transform_order_data"]
            )

            if not api_funcs or not mapping_funcs:
                logger.error(f"Error loading broker-specific modules for {broker}")
                return "Error loading broker-specific modules", 500

            order_data = api_funcs["get_order_book"](auth_token)
            if "status" in order_data and order_data["status"] == "error":
                logger.error("Error in order data response")
                return redirect(url_for("auth.logout"))

            order_data = mapping_funcs["map_order_data"](order_data=order_data)
            order_data = normalise_book_rows(mapping_funcs["transform_order_data"](order_data))

        csv_data = generate_orderbook_csv(order_data)
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=orderbook.csv"},
        )
    except Exception as e:
        logger.exception(f"Error exporting orderbook: {str(e)}")
        return "Error exporting orderbook", 500


@orders_bp.route("/tradebook/export")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def export_tradebook():
    try:
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker = session.get("broker")

        if auth_token is None:
            logger.warning(f"No auth token found for user {login_username}")
            return redirect(url_for("auth.logout"))

        # Check if in analyze mode and route accordingly
        if get_analyze_mode():
            # Get API key for sandbox mode
            api_key = get_api_key_for_tradingview(login_username)
            if api_key:
                success, response, status_code = get_tradebook(api_key=api_key)
                if not success:
                    logger.error("Failed to get tradebook data in analyze mode")
                    return "Error getting tradebook data", 500
                tradebook_data = response.get("data", [])
            else:
                logger.error("No API key found for analyze mode")
                return "API key required for analyze mode", 400
        else:
            # Use live broker
            if not broker:
                logger.error("Broker not set in session")
                return "Broker not set in session", 400

            api_funcs = dynamic_import(broker, "api.order_api", ["get_trade_book"])
            mapping_funcs = dynamic_import(
                broker, "mapping.order_data", ["map_trade_data", "transform_tradebook_data"]
            )

            if not api_funcs or not mapping_funcs:
                logger.error(f"Error loading broker-specific modules for {broker}")
                return "Error loading broker-specific modules", 500

            tradebook_data = api_funcs["get_trade_book"](auth_token)
            if "status" in tradebook_data and (
                tradebook_data["status"] == "error"
                or (
                    tradebook_data["status"] == "failure"
                    and not says_no_positions(tradebook_data)
                )
            ):
                logger.error("Error in tradebook data response")
                return redirect(url_for("auth.logout"))

            tradebook_data = mapping_funcs["map_trade_data"](tradebook_data)
            tradebook_data = mapping_funcs["transform_tradebook_data"](tradebook_data)

        csv_data = generate_tradebook_csv(tradebook_data)
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=tradebook.csv"},
        )
    except Exception as e:
        logger.exception(f"Error exporting tradebook: {str(e)}")
        return "Error exporting tradebook", 500


@orders_bp.route("/positions/export")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def export_positions():
    try:
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker = session.get("broker")

        if auth_token is None:
            logger.warning(f"No auth token found for user {login_username}")
            return redirect(url_for("auth.logout"))

        # One read path for Live and Sandbox: the position book service
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)
            if not api_key:
                logger.error("No API key found for analyze mode")
                return "API key required for analyze mode", 400
            success, response, status_code = get_positionbook(api_key=api_key)
        else:
            if not broker:
                logger.error("Broker not set in session")
                return "Broker not set in session", 400
            success, response, status_code = get_positionbook(auth_token=auth_token, broker=broker)

        if not success:
            logger.error(f"Failed to export positions: {response.get('message')}")
            return response.get("message", "Error getting positions data"), 500
        positions_data = response.get("data", [])

        csv_data = generate_positions_csv(positions_data)
        return Response(
            csv_data,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=positions.csv"},
        )
    except Exception as e:
        logger.exception(f"Error exporting positions: {str(e)}")
        return "Error exporting positions", 500


def _key_after_send(username: str) -> str | None:
    """The key, once an order may be at the broker: unreadable costs the log, not the reply."""
    try:
        return get_api_key_for_tradingview(username)
    except ApiKeyUnreadable:
        return None


@orders_bp.route("/close_position", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@track_latency("CLOSE")
@idempotent("ui_close_position", owner=session_owner)
def close_position():
    """Close a specific position - uses broker API in live mode, placesmartorder service in analyze mode"""
    try:
        # Get data from request
        data = request.json
        symbol = data.get("symbol")
        exchange = data.get("exchange")
        product = data.get("product")

        if not all([symbol, exchange, product]):
            return jsonify(
                {
                    "status": "error",
                    "message": "Missing required parameters (symbol, exchange, product)",
                }
            ), 400

        in_sandbox = get_analyze_mode()
        refusal = _refuse_other_mode(data, in_sandbox)
        if refusal is not None:
            return refusal

        # Get auth token from session
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        # Check if in analyze mode
        if in_sandbox:
            # In analyze mode, use placesmartorder service with quantity=0 and position_size=0
            api_key = get_api_key_for_tradingview(login_username)

            if not api_key:
                return jsonify(
                    {"status": "error", "message": "API key not found for analyze mode"}
                ), 401

            # Prepare order data for placesmartorder service (without apikey in data)
            order_data = {
                "strategy": "UI Exit Position",
                "exchange": exchange,
                "symbol": symbol,
                "action": "BUY",  # Will be determined by smart order logic
                "product_type": product,
                "pricetype": "MARKET",
                "quantity": "0",
                "price": "0",
                "trigger_price": "0",
                "disclosed_quantity": "0",
                "position_size": "0",  # Setting to 0 to close the position
            }

            # Use placesmartorder service for analyze mode
            from services.place_smart_order_service import place_smart_order

            # Pass api_key as a separate parameter for analyze mode
            with paper_trading():
                success, response_data, status_code = place_smart_order(
                    order_data=order_data, api_key=api_key
                )
            if success:
                from services.reduce_only_service import leftover_stops

                warning = leftover_stops(
                    api_key, auth_token, broker_name, True, symbol, exchange, product
                )
                if warning:
                    response_data["warning"] = warning.strip()
            return jsonify(response_data), status_code

        # Live mode - continue with existing logic
        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        # Dynamically import broker-specific modules for API
        api_funcs = dynamic_import(
            broker_name, "api.order_api", ["place_smartorder_api", "get_open_position"]
        )

        if not api_funcs:
            logger.error(f"Error loading broker-specific modules for {broker_name}")
            return jsonify({"status": "error", "message": "Error loading broker modules"}), 500

        # Get the functions we need
        place_smartorder_api = api_funcs["place_smartorder_api"]

        # Prepare order data for direct broker API call
        order_data = {
            "strategy": "UI Exit Position",
            "exchange": exchange,
            "symbol": symbol,
            "action": "BUY",  # Will be determined by the smart order API based on current position
            "product": product,
            "pricetype": "MARKET",
            "quantity": "0",
            "price": "0",
            "trigger_price": "0",
            "disclosed_quantity": "0",
            "position_size": "0",  # Setting to 0 to close the position
        }

        def log_failed_exit(message, response_data):
            """A refused, partly sent or unanswered Exit belongs in the API log, as placesmartorder's does."""
            api_key = _key_after_send(login_username)
            if not api_key:
                return
            from events import OrderFailedEvent
            from utils.event_bus import bus

            bus.publish(OrderFailedEvent(
                mode="live",
                api_type="closeposition",
                symbol=symbol,
                exchange=exchange,
                request_data={**order_data, "api_type": "closeposition"},
                response_data=response_data,
                api_key=api_key,
                error_message=message,
            ))

        # Call the broker API directly
        unanswered: list[str] = []
        try:
            with exit_claim(broker_name, symbol, exchange, product) as is_ours:
                if not is_ours:
                    response_data = {"status": "error", "message": EXIT_UNDER_WAY.format(symbol=symbol)}
                    log_failed_exit(response_data["message"], response_data)
                    return jsonify(response_data), 409
                with watch_for_unanswered_writes() as unanswered:
                    res, response, orderid = place_smartorder_api(order_data, auth_token)
        except Exception as e:
            log_failed_exit(str(e), {"status": "error", "message": str(e)})
            if not unanswered:
                raise
            logger.exception(f"Exit of {symbol} got no answer from the broker")
            return jsonify(
                {"status": "error", "message": UNANSWERED_ORDER_MESSAGE, "outcome_unknown": True}
            ), 502

        # Format the response based on presence of orderid and broker's response
        if orderid:
            response_data = {
                "status": "success",
                "message": response.get("message")
                if response and "message" in response
                else "Position close order placed successfully.",
                "orderid": orderid,
            }
            status_code = 200

            # Publish event for logging, socketio, and telegram (fixes missing API log)
            api_key = _key_after_send(login_username)
            from services.reduce_only_service import leftover_stops

            warning = leftover_stops(
                api_key, auth_token, broker_name, False, symbol, exchange, product
            )
            if warning:
                response_data["warning"] = warning.strip()
            if api_key:
                from events import PositionClosedEvent
                from utils.event_bus import bus

                log_request = order_data.copy()
                log_request["api_type"] = "closeposition"

                bus.publish(PositionClosedEvent(
                    mode="live",
                    api_type="closeposition",
                    symbol=symbol,
                    exchange=exchange,
                    product=product,
                    orderid=str(orderid),
                    message="Position close order placed successfully.",
                    request_data=log_request,
                    response_data=response_data,
                    api_key=api_key,
                ))
        else:
            # No orderid, definite error
            response_data = {
                "status": "error",
                "message": response.get("message")
                if response and "message" in response
                else "Failed to close position (broker did not return order ID).",
            }
            if partly_sent(response):
                from services.reduce_only_service import name_stops_after_partial

                response_data["closed_quantity"] = response["closed_quantity"]
                name_stops_after_partial(
                    response_data, _key_after_send(login_username),
                    auth_token, broker_name, False, order_data,
                )
            if res and hasattr(res, "status") and isinstance(res.status, int) and res.status >= 400:
                status_code = res.status  # Use broker's HTTP error code if available
            else:
                status_code = 400  # Default to Bad Request
            if unanswered:  # it may be at the broker: not a refusal, and never sent again by itself
                response_data["message"] = unanswered_message(response)
                response_data["outcome_unknown"] = True
                status_code = 502
            # "success" without an order id is "nothing to close", not a failure.
            if not (response and response.get("status") == "success"):
                log_failed_exit(response_data["message"], response_data)

        return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in close_position endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/close_all_positions", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@track_latency("CLOSE")
@idempotent("ui_close_all_positions", owner=session_owner)
def close_all_positions():
    """Close all open positions using the broker API"""
    try:
        # Get auth token from session
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        # Import necessary functions
        from database.auth_db import get_api_key_for_tradingview
        from database.settings_db import get_analyze_mode
        from services.close_position_service import close_position

        in_sandbox = get_analyze_mode()
        refusal = _refuse_other_mode(request.get_json(silent=True), in_sandbox)
        if refusal is not None:
            return refusal

        # Get API key for analyze mode
        api_key = None
        if in_sandbox:
            api_key = get_api_key_for_tradingview(login_username)

        # Call the service with appropriate parameters
        with analyze_mode_pinned(bool(in_sandbox)):
            success, response_data, status_code = close_position(
                position_data={}, api_key=api_key, auth_token=auth_token, broker=broker_name
            )

        # Format the response for UI
        if success and status_code == 200:
            done = {
                "status": "success",
                "message": response_data.get("message", "All Open Positions Squared Off"),
            }
            if response_data.get("warning"):
                done["warning"] = response_data["warning"]
            return jsonify(done), 200
        else:
            return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in close_all_positions endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/cancel_all_orders", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@idempotent("ui_cancel_all_orders", owner=session_owner)
@in_the_screens_mode()
def cancel_all_orders_ui():
    """Cancel all open orders using the broker API from UI"""
    try:
        # Get auth token from session
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        # Import necessary functions
        from database.auth_db import get_api_key_for_tradingview
        from database.settings_db import get_analyze_mode
        from services.cancel_all_order_service import cancel_all_orders

        # Get API key for analyze mode
        api_key = None
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)

        # Call the service with appropriate parameters
        success, response_data, status_code = cancel_all_orders(
            order_data={}, api_key=api_key, auth_token=auth_token, broker=broker_name
        )

        # Format the response for UI
        if success and status_code == 200:
            canceled_count = len(response_data.get("canceled_orders", []))
            failed_count = len(response_data.get("failed_cancellations", []))

            if canceled_count > 0 or failed_count == 0:
                message = f"Successfully canceled {canceled_count} orders"
                if failed_count > 0:
                    message += f" (Failed to cancel {failed_count} orders)"
                return jsonify(
                    {
                        "status": "success",
                        "message": message,
                        "canceled_orders": response_data.get("canceled_orders", []),
                        "failed_cancellations": response_data.get("failed_cancellations", []),
                    }
                ), 200
            else:
                return jsonify({"status": "info", "message": "No open orders to cancel"}), 200
        else:
            return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in cancel_all_orders_ui endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/cancel_order", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@idempotent("ui_cancel_order", owner=session_owner)
@in_the_screens_mode()
def cancel_order_ui():
    """Cancel a single order using the broker API from UI"""
    try:
        # Get auth token from session
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        # Get order ID from request
        data = request.get_json()
        orderid = data.get("orderid")

        if not orderid:
            return jsonify({"status": "error", "message": "Order ID is required"}), 400

        # Import necessary functions
        from database.auth_db import get_api_key_for_tradingview
        from database.settings_db import get_analyze_mode
        from services.cancel_order_service import cancel_order

        # Get API key for analyze mode
        api_key = None
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)

        # Call the service with appropriate parameters
        success, response_data, status_code = cancel_order(
            orderid=orderid, api_key=api_key, auth_token=auth_token, broker=broker_name
        )

        return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in cancel_order_ui endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/modify_gtt_order", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@idempotent("ui_modify_gtt_order", owner=session_owner)
@in_the_screens_mode()
def modify_gtt_order_ui():
    """Modify an active GTT trigger from the UI (session-auth).

    Accepts the flat replacement body — same shape as PlaceGTTOrder plus
    ``trigger_id``. ``last_price`` is fetched server-side by the broker.
    """
    try:
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        data = request.get_json() or {}
        trigger_id = data.get("trigger_id")
        if not trigger_id:
            return jsonify({"status": "error", "message": "trigger_id is required"}), 400

        from services.modify_gtt_order_service import modify_gtt_order

        api_key = None
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)

        order_data = {
            "trigger_id": str(trigger_id),
            "strategy": data.get("strategy", "GTT Modify"),
            "symbol": data.get("symbol"),
            "exchange": data.get("exchange"),
            "trigger_type": data.get("trigger_type"),
            "action": data.get("action"),
            "product": data.get("product"),
            "quantity": data.get("quantity"),
            "pricetype": data.get("pricetype", "LIMIT"),
            "price": data.get("price"),
            "triggerprice_sl": data.get("triggerprice_sl"),
            "triggerprice_tg": data.get("triggerprice_tg"),
            "stoploss": data.get("stoploss"),
            "target": data.get("target"),
        }

        # One validation for both doors (REST loads the same schema); the session stands in for the key.
        try:
            order_data = ModifyGTTOrderSchema().load({**order_data, "apikey": "session"})
        except ValidationError as err:
            return jsonify({"status": "error", "message": str(err.messages)}), 400
        order_data.pop("apikey")

        success, response_data, status_code = modify_gtt_order(
            order_data=order_data,
            api_key=api_key,
            auth_token=auth_token,
            broker=broker_name,
        )
        return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in modify_gtt_order_ui endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/cancel_gtt_order", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@idempotent("ui_cancel_gtt_order", owner=session_owner)
@in_the_screens_mode()
def cancel_gtt_order_ui():
    """Cancel a GTT trigger using the broker API from UI (session-auth)."""
    try:
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        data = request.get_json() or {}
        trigger_id = data.get("trigger_id")
        if not trigger_id:
            return jsonify({"status": "error", "message": "trigger_id is required"}), 400

        from services.cancel_gtt_order_service import cancel_gtt_order

        api_key = None
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)

        success, response_data, status_code = cancel_gtt_order(
            trigger_id=str(trigger_id),
            api_key=api_key,
            auth_token=auth_token,
            broker=broker_name,
        )
        return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in cancel_gtt_order_ui endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/modify_order", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
@idempotent("ui_modify_order", owner=session_owner)
@in_the_screens_mode()
def modify_order_ui():
    """Modify an order using the broker API from UI"""
    try:
        # Get auth token from session
        login_username = session["user"]
        auth_token = get_auth_token(login_username)
        broker_name = session.get("broker")

        if not auth_token or not broker_name:
            return jsonify({"status": "error", "message": "Authentication error"}), 401

        # Get order data from request
        data = request.get_json()
        orderid = data.get("orderid")

        if not orderid:
            return jsonify({"status": "error", "message": "Order ID is required"}), 400

        # Import necessary functions
        from database.auth_db import get_api_key_for_tradingview
        from database.settings_db import get_analyze_mode
        from services.modify_order_service import modify_order

        # Get API key for analyze mode
        api_key = None
        if get_analyze_mode():
            api_key = get_api_key_for_tradingview(login_username)

        # Build order data for modification
        order_data = {
            "orderid": orderid,
            "symbol": data.get("symbol"),
            "exchange": data.get("exchange"),
            "action": data.get("action"),
            "product": data.get("product"),
            "pricetype": data.get("pricetype"),
            "price": data.get("price"),
            "quantity": data.get("quantity"),
            "disclosed_quantity": data.get("disclosed_quantity", 0),
            "trigger_price": data.get("trigger_price", 0),
        }

        # Call the service with appropriate parameters
        success, response_data, status_code = modify_order(
            order_data=order_data, api_key=api_key, auth_token=auth_token, broker=broker_name
        )

        return jsonify(response_data), status_code

    except Exception as e:
        logger.exception(f"Error in modify_order_ui endpoint: {str(e)}")
        return jsonify({"status": "error", "message": f"An error occurred: {str(e)}"}), 500


@orders_bp.route("/action-center")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def action_center():
    """
    Action Center - Manage pending semi-automated orders
    Similar to orderbook but for pending approval orders
    """
    login_username = session["user"]

    # Get filter from query params
    status_filter = request.args.get("status", "pending")  # pending, approved, rejected, all

    # Get action center data
    from services.action_center_service import get_action_center_data

    if status_filter == "all":
        success, response, status_code = get_action_center_data(login_username, status_filter=None)
    else:
        success, response, status_code = get_action_center_data(
            login_username, status_filter=status_filter
        )

    if not success:
        logger.error(
            f"Failed to get action center data: {response.get('message', 'Unknown error')}"
        )
        return render_template(
            "action_center.html",
            order_data=[],
            order_stats={},
            current_filter=status_filter,
            login_username=login_username,
        )

    data = response.get("data", {})
    order_data = data.get("orders", [])
    order_stats = data.get("statistics", {})

    return render_template(
        "action_center.html",
        order_data=order_data,
        order_stats=order_stats,
        current_filter=status_filter,
        login_username=login_username,
    )


#: What the operator reads when another screen approved or rejected the order
#: first. Approval is compare-and-set, so the second request is refused. Under
#: the gthread worker only: eventlet and the development server answer as they
#: always have ("Failed to approve order", 400), because gthread is opt-in and an
#: install that has not chosen it sees no change.
ACTION_CENTER_ALREADY_HANDLED_MESSAGE = (
    "This order was already approved or rejected. Check the Action Center."
)


def _pending_order_already_handled(order_id, login_username):
    """True when the order exists for this user and is no longer pending.

    Tells a lost approval (another request approved or rejected it first)
    apart from a failure to approve, so the operator is told which happened.
    """
    from database.action_center_db import get_pending_order_by_id

    try:
        order = get_pending_order_by_id(order_id)
    except Exception:
        logger.exception(f"Could not re-read pending order {order_id}")
        return False
    return bool(order is not None and order.user_id == login_username and order.status != "pending")


#: What to do after an approval that was placed only in part.
_CHECK_WHAT_IS_OPEN = "Check the order book and positions before sending anything again"


@orders_bp.route("/action-center/approve/<int:order_id>", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def approve_pending_order_route(order_id):
    """Approve a pending order and execute it"""
    login_username = session["user"]

    from database.action_center_db import approve_pending_order
    from extensions import socketio
    from services.pending_order_execution_service import (
        ALREADY_SUBMITTING_MESSAGE,
        ALREADY_SUBMITTING_STATUS,
        RETURNED_TO_PENDING,
        execute_approved_order,
    )

    # Fork: an entry past its expiry is withdrawn here and never sent.
    expired = expire_if_due(order_id, login_username)
    if expired:
        return jsonify({"status": "error", "message": expired}), 409

    # Fork (Trade D854): read before the send changes what the books show.
    hedge_warning = _hedge_warning(order_id, login_username)

    # Approve the order
    success = approve_pending_order(order_id, login_username, login_username)

    if (
        not success
        and runtime.gthread_active()
        and _pending_order_already_handled(order_id, login_username)
    ):
        # Another request approved or rejected it first. Nothing was sent by
        # this one, and nothing must be: the winner owns the order.
        return jsonify({"status": "error", "message": ACTION_CENTER_ALREADY_HANDLED_MESSAGE}), 409

    if success:
        # Execute the order
        exec_success, response_data, status_code = execute_approved_order(order_id)

        if not exec_success and response_data.get("message") == ALREADY_SUBMITTING_MESSAGE:
            # The order is already on its way to the broker from another
            # request, which has announced it. Not an execution failure.
            return jsonify(
                {"status": "error", "message": response_data.get("message")}
            ), ALREADY_SUBMITTING_STATUS

        if not exec_success and response_data.get(RETURNED_TO_PENDING):
            # Never sent, and back in the pending list to approve again. Not
            # "approved but failed": the page refreshes and shows it pending.
            socketio.emit(
                "pending_order_updated",
                {"action": "returned", "order_id": order_id, "user_id": login_username},
            )
            return jsonify(
                {"status": "error", "message": response_data.get("message")}
            ), status_code

        # Emit socket event to notify about order approval
        socketio.emit(
            "pending_order_updated",
            {"action": "approved", "order_id": order_id, "user_id": login_username},
        )

        if exec_success:
            not_placed = response_data.get("not_placed")
            return jsonify(
                {
                    "status": "warning" if not_placed or hedge_warning else "success",
                    "message": (
                        f"Order approved, but not all of it was placed. {not_placed}. "
                        + _CHECK_WHAT_IS_OPEN
                        if not_placed
                        else "Order approved and sent to the broker"
                    )
                    + (f". {response_data['warning']}" if response_data.get("warning") else "")
                    + (f". {hedge_warning}" if hedge_warning else ""),
                    "broker_order_id": response_data.get("broker_order_id")
                    or response_data.get("orderid")
                    or response_data.get("trigger_id"),
                }
            )
        else:
            reason = response_data.get("message")
            return jsonify(
                {
                    "status": "warning",
                    # The page shows only ``message``, and a 409 refusal lands in its error path.
                    "message": "Order approved but execution failed"
                    + (f": {reason}" if reason else ""),
                    "error": reason,
                }
            ), status_code
    else:
        return jsonify({"status": "error", "message": "Failed to approve order"}), 400


@orders_bp.route("/action-center/reject/<int:order_id>", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def reject_pending_order_route(order_id):
    """Reject a pending order"""
    login_username = session["user"]
    data = request.json
    reason = data.get("reason", "No reason provided")

    from database.action_center_db import reject_pending_order
    from extensions import socketio

    success = reject_pending_order(order_id, reason, login_username, login_username)

    if success:
        # Emit socket event to notify about order rejection
        socketio.emit(
            "pending_order_updated",
            {"action": "rejected", "order_id": order_id, "user_id": login_username},
        )

        return jsonify({"status": "success", "message": "Order rejected successfully"})
    else:
        return jsonify({"status": "error", "message": "Failed to reject order"}), 400


@orders_bp.route("/action-center/delete/<int:order_id>", methods=["DELETE"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def delete_pending_order_route(order_id):
    """Delete a pending order (only if not pending)"""
    login_username = session["user"]

    from database.action_center_db import delete_pending_order
    from extensions import socketio

    # Fork (Trade D854): the record of a lost hedge stays while its sell waits.
    if keeps_lost_hedge(order_id, login_username):
        return jsonify(
            {
                "status": "error",
                "message": "Not deleted: a sell is still waiting beside this buy. Approve or "
                "reject that sell first.",
            }
        ), 409

    success = delete_pending_order(order_id, login_username)

    if success:
        # Emit socket event to notify about order deletion
        socketio.emit(
            "pending_order_updated",
            {"action": "deleted", "order_id": order_id, "user_id": login_username},
        )

        return jsonify({"status": "success", "message": "Order deleted successfully"})
    else:
        return jsonify({"status": "error", "message": "Failed to delete order"}), 400


@orders_bp.route("/action-center/count")
@check_session_validity
def action_center_count():
    """Get count of pending orders for badge"""
    login_username = session["user"]

    from database.action_center_db import get_pending_count

    count = get_pending_count(login_username)

    return jsonify({"count": count})


_LEFT_PENDING_MESSAGE = (
    "Left pending: a buy approved with it is not confirmed filled, so selling could leave an "
    "uncovered short. Check the buy, then approve it by itself if you still want it."
)


def _derivative_sides(order) -> set[str]:
    """The sides a queued order trades on derivative contracts."""
    return {str(leg.get("action") or "").upper() for leg in _derivative_legs(order)[1]}


def _unfilled_earlier_buys(user_id: str) -> list[tuple[str, int]]:
    """Derivative BUYs approved today that the order book does not show filled, as
    ``(underlying, pending order id)``. An unreadable book shows nothing filled."""
    from database.action_center_db import NO_ACTION, get_ist_timestamp, get_pending_orders

    today = get_ist_timestamp()[:10]
    book = None
    unfilled = []
    for row in get_pending_orders(user_id, status="approved"):
        if not str(row.approved_at_ist or "").startswith(today) or row.broker_status == NO_ACTION:
            continue
        data, legs = _derivative_legs(row)
        buys = [leg for leg in legs if str(leg.get("action") or "").upper() == "BUY"]
        # A buy queued in the other mode (Sandbox or Live) hedges nothing here.
        queued = data.get("queued_analyze")
        if not buys or (isinstance(queued, bool) and queued is not bool(get_analyze_mode())):
            continue
        if book is None:
            book = _order_book_by_id(user_id)
        ids = str(row.broker_order_id or "").split(",")
        sent = [book[i] for i in ids if i in book]
        sent = [o for o in sent if str(o.get("action") or "").upper() == "BUY"]
        unlisted = any(i not in book for i in ids)  # an order not shown is not shown filled
        for leg in buys:
            symbol = leg.get("symbol")
            mine = [o for o in sent if o.get("symbol") == symbol] if symbol else sent
            if (
                unlisted
                or len(mine) < (1 if symbol else len(buys))
                or any(str(o.get("order_status") or "").lower() != "complete" for o in mine)
                # A smart order's quantity is not what it sends: it goes by its target.
                or (row.api_type != "smartorder" and not _covers_queued(mine, buys, symbol))
            ):
                unfilled.append((_underlying(leg, data), row.id))
    return unfilled


def _missing_hedge(order: PendingOrder, user_id: str, unfilled_earlier: list[tuple[str, int]]) -> str | None:
    """Why a queued sell-only derivative order may go out without its hedge, or None."""
    if _derivative_sides(order) != {"SELL"}:
        return None
    data, legs = _derivative_legs(order)
    sold = {_underlying(leg, data) for leg in legs}
    for bought, row_id in unfilled_earlier:
        if sold and (not bought or "" in sold or bought in sold):
            return f"a buy approved earlier today (order {row_id}) is not shown filled"
    return lost_hedge(order, user_id)  # Fork (Trade D854)


def _hedge_warning(order_id: int, user_id: str) -> str:
    """What to tell a trader who approves one sell by itself (their choice, D714(4)). Never
    raises and never blocks."""
    from database.action_center_db import get_pending_order_by_id

    try:
        order = get_pending_order_by_id(order_id)
        if order is None or order.user_id != user_id or _derivative_sides(order) != {"SELL"}:
            return ""
        why = _missing_hedge(order, user_id, _unfilled_earlier_buys(user_id))
    except Exception:
        logger.exception(f"Could not check the hedge of pending order {order_id}")
        why = "its hedge could not be checked"
    return f"Warning: {why}. Check your positions for an uncovered short" if why else ""


def _covers_queued(sent: list[dict], buys: list[dict], symbol: str | None) -> bool:
    """Whether the filled orders ``sent`` add up to what was queued for ``symbol`` (every buy
    when None): a split or sliced buy partly refused leaves complete orders for only part of it."""
    try:
        wanted = sum(float(b["quantity"]) for b in buys if not symbol or b.get("symbol") == symbol)
        return sum(float(o["quantity"]) for o in sent) >= wanted
    except (KeyError, TypeError, ValueError):
        return False


def _order_book_by_id(user_id: str) -> dict:
    """This user's order book (sandbox or live, as the mode says) by order id; empty if unread."""
    try:
        api_key = get_api_key_for_tradingview(user_id)
        ok, response, _ = get_orderbook(api_key=api_key) if api_key else (False, {}, 403)
        orders = (response.get("data") or {}).get("orders") if ok else None
        return {str(order.get("orderid")): order for order in orders or []}
    except Exception:
        logger.exception("Could not read the order book for Approve All")
        return {}


def _buy_order_ids(order, response_data) -> list:
    """The broker order ids of a sent row's derivative BUYs; empty when any of them has none."""
    data = json.loads(order.order_data)
    rows = response_data.get("results")
    if not isinstance(rows, list):
        order_id = response_data.get("orderid") or response_data.get("broker_order_id")
        # Freeze slices: every one of them, not the first alone.
        return response_data.get("orderids") or ([order_id] if order_id else [])
    if order.api_type == "basketorder":
        wanted = {
            leg.get("symbol")
            for leg in data.get("orders") or []
            if str(leg.get("action") or "").upper() == "BUY"
            and leg.get("exchange") in _DERIVATIVE_EXCHANGES
        }
        rows = [row for row in rows if row.get("symbol") in wanted]
        if wanted - {row.get("symbol") for row in rows}:
            return []
    elif order.api_type == "optionsmultiorder":
        rows = [row for row in rows if str(row.get("action") or "").upper() == "BUY"]
    rows = [leaf for row in rows for leaf in row.get("split_results") or [row]]
    if not all(map(leg_accepted, rows)):
        return []
    return [order_id for row in rows for order_id in row.get("orderids") or [row["orderid"]]]


def _buys_filled(order_ids: list, user_id: str) -> bool:
    """The basket's fill check, on this user's session. Unreadable is not filled."""
    try:
        api_key = get_api_key_for_tradingview(user_id)
    except ApiKeyUnreadable:
        return False
    auth_token, broker = get_auth_token_broker(api_key) if api_key else (None, None)
    return bool(auth_token) and hedge_filled(order_ids, api_key, auth_token, broker)


def _approval_key(order) -> tuple:
    return ("BUY" not in _derivative_sides(order), order.id)


@orders_bp.route("/action-center/approve-all", methods=["POST"])
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def approve_all_pending_orders():
    """Approve and execute all pending orders"""
    login_username = session["user"]

    from database.action_center_db import (
        approve_pending_order,
        find_earlier_twin,
        get_pending_orders,
    )
    from extensions import socketio
    from services.pending_order_execution_service import (
        ALREADY_SUBMITTING_MESSAGE,
        RETURNED_TO_PENDING,
        execute_approved_order,
    )

    # The already-handled reporting below is gthread only. Eventlet and the
    # development server answer exactly as they always have.
    gthread = runtime.gthread_active()

    # Get all pending orders for this user
    pending_orders = get_pending_orders(login_username, status="pending")

    if not pending_orders:
        return jsonify({"status": "info", "message": "No pending orders to approve"}), 200

    # Track results
    approved_count = 0
    executed_count = 0
    partial = []  # executed, but not every leg of it was placed
    failed_executions = []
    # Fork: entries past their expiry are withdrawn first and never sent.
    waiting = []
    for order in pending_orders:
        expired = expire_if_due(order.id, login_username)
        if expired:
            failed_executions.append({"order_id": order.id, "error": expired})
        else:
            waiting.append(order)
    pending_orders = waiting
    if not pending_orders:
        return jsonify(
            {
                "status": "warning",
                "message": ". ".join(
                    f"Order {failed['order_id']}: {failed['error']}" for failed in failed_executions
                ),
                "approved_count": 0,
                "executed_count": 0,
                "failed_executions": failed_executions,
            }
        ), 200
    # Orders another screen approved, rejected or sent first. Not failures:
    # nothing was sent for them by this request, which is what must happen.
    already_handled = []

    # Fork (Trade D714): buys first, then oldest first, so a hedge goes before its short;
    # the sell-only derivative orders stay pending unless every buy before them is shown filled.
    buy_failed = False
    buy_ids: list = []

    # Buys approved earlier today and still not filled hedge nothing either.
    unfilled_earlier = (
        _unfilled_earlier_buys(login_username)
        if any(_derivative_sides(order) == {"SELL"} for order in pending_orders)
        else []
    )

    # Approve and execute each order
    for order in sorted(pending_orders, key=_approval_key):
        sides = _derivative_sides(order)
        missing = _missing_hedge(order, login_username, unfilled_earlier)
        if missing:
            message = (
                f"Left pending: {missing}, so selling could leave an uncovered short. Check it, "
                "then approve this sell by itself if you still want it."
            )
            failed_executions.append({"order_id": order.id, "error": message})
            continue
        if sides == {"SELL"} and buy_ids and not buy_failed:
            buy_failed = not _buys_filled(buy_ids, login_username)
            buy_ids = []
        if buy_failed and sides == {"SELL"}:
            failed_executions.append({"order_id": order.id, "error": _LEFT_PENDING_MESSAGE})
            continue

        # Fork (Trade D849): a script that sends its order again while the first one waits
        # must not have both sent by one click. The later one stays pending.
        twin = find_earlier_twin(order)
        if twin is not None:
            message = (
                f"Left pending: identical to order {twin}, which was still waiting when this "
                "one arrived. Approve it by itself if you want both."
            )
            failed_executions.append({"order_id": order.id, "error": message})
            buy_failed = buy_failed or "BUY" in sides
            continue

        # Approve the order
        success = approve_pending_order(order.id, login_username, login_username)

        if not success:
            if gthread and _pending_order_already_handled(order.id, login_username):
                already_handled.append(order.id)
            # Taken or rejected elsewhere, or not approved: its fill is not known here.
            buy_failed = buy_failed or "BUY" in sides
            continue

        approved_count += 1

        # Execute the order
        exec_success, response_data, status_code = execute_approved_order(order.id)

        if exec_success:
            executed_count += 1
            if response_data.get("not_placed"):
                partial.append((order.id, response_data["not_placed"]))
            if "BUY" in sides:
                ids = _buy_order_ids(order, response_data)
                buy_failed = buy_failed or not ids
                buy_ids += ids
        elif gthread and response_data.get("message") == ALREADY_SUBMITTING_MESSAGE:
            already_handled.append(order.id)
        else:
            if response_data.get(RETURNED_TO_PENDING):
                approved_count -= 1  # never sent, and pending again
            buy_failed = buy_failed or "BUY" in sides
            failed_executions.append(
                {"order_id": order.id, "error": response_data.get("message", "Unknown error")}
            )

    # Emit socket event to notify about batch approval
    socketio.emit(
        "pending_order_updated",
        {"action": "batch_approved", "user_id": login_username, "count": approved_count},
    )

    # Prepare response message
    if gthread and approved_count == 0 and already_handled:
        message = (
            "These orders were already approved or rejected from another screen, so "
            "none were sent again. Check the Action Center."
        )
        status = "warning"
    elif partial:
        message = (
            f"Approved {approved_count} orders. {executed_count} sent to the broker, "
            f"{len(partial)} of them only in part"
            + (f", {len(failed_executions)} failed" if failed_executions else "")
        )
        status = "warning"
    elif approved_count == executed_count and not failed_executions:
        message = f"Approved and sent all {approved_count} orders"
        status = "success"
    elif gthread and not failed_executions:
        message = f"Approved {approved_count} orders. {executed_count} sent to the broker"
        status = "success"
    elif executed_count > 0:
        message = f"Approved {approved_count} orders. {executed_count} sent to the broker, {len(failed_executions)} failed"
        status = "warning"
    elif approved_count:
        message = f"Approved {approved_count} orders but all executions failed"
        status = "error"
    else:
        message = "No order was sent"
        status = "error"

    if gthread and already_handled and approved_count:
        count = len(already_handled)
        message += (
            f". {count} {'order was' if count == 1 else 'orders were'} already handled "
            "from another screen and not sent again"
        )

    # The page shows only ``message``, so every failure says why here; a long batch is capped.
    for order_id, not_placed in partial[:5]:
        message += f". Order {order_id}: {not_placed}"
    if len(partial) > 5:
        message += f". {len(partial) - 5} more placed only in part"
    if partial:
        message += f". {_CHECK_WHAT_IS_OPEN}"
    for failed in failed_executions[:5]:
        message += f". Order {failed['order_id']}: {str(failed['error']).rstrip('.')}"
    if len(failed_executions) > 5:
        message += f". {len(failed_executions) - 5} more failed: see each order in the Action Center"

    result = {
        "status": status,
        "message": message,
        "approved_count": approved_count,
        "executed_count": executed_count,
        "failed_executions": failed_executions,
    }
    if gthread:
        result["already_handled"] = already_handled
    return jsonify(result), 200


@orders_bp.route("/action-center/api/data")
@check_session_validity
@limiter.limit(API_RATE_LIMIT)
def action_center_api_data():
    """
    Action Center JSON API - Get pending/approved/rejected orders data
    For React SPA consumption
    """
    login_username = session["user"]

    # Get filter from query params
    status_filter = request.args.get("status", "pending")  # pending, approved, rejected, all

    # Get action center data
    from services.action_center_service import get_action_center_data

    if status_filter == "all" or not status_filter:
        success, response, status_code = get_action_center_data(login_username, status_filter=None)
    else:
        success, response, status_code = get_action_center_data(
            login_username, status_filter=status_filter
        )

    if not success:
        logger.error(
            f"Failed to get action center data: {response.get('message', 'Unknown error')}"
        )
        return jsonify(
            {
                "status": "error",
                "message": response.get("message", "Failed to get action center data"),
                "data": {
                    "orders": [],
                    "statistics": {
                        "total_pending": 0,
                        "total_approved": 0,
                        "total_unconfirmed": 0,
                        "total_rejected": 0,
                        "total_buy_orders": 0,
                        "total_sell_orders": 0,
                    },
                },
            }
        ), status_code

    return jsonify({"status": "success", "data": response.get("data", {})})
