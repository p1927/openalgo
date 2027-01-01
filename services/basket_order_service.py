import contextlib
import copy
import importlib
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from typing import Any

from database.auth_db import get_auth_token_broker
from database.settings_db import (
    analyze_mode_pinned,
    get_analyze_mode,
    mode_change_refusal,
    one_destination,
)
from events import AnalyzerErrorEvent, BasketCompletedEvent, OrderFailedEvent
from services.reduce_only_service import send_freeze_safe
from utils.broker_backpressure import BrokerBusyError
from utils.constants import (
    REQUIRED_ORDER_FIELDS,
    VALID_ACTIONS,
    VALID_EXCHANGES,
    VALID_PRICE_TYPES,
    VALID_PRODUCT_TYPES,
)
from utils.event_bus import bus
from utils.freeze_slices import partly_sent, unanswered_message
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE, watch_for_unanswered_writes
from utils.logging import get_logger
from utils.order_outcome import (
    all_filled,
    leg_accepted,
    refusal_reason,
    refused_reply,
    unclear_reply,
)
from utils.sandbox_routing import has_own_paper_venue

# Initialize logger
logger = get_logger(__name__)



def emit_analyzer_error(request_data: dict[str, Any], error_message: str) -> dict[str, Any]:
    """
    Helper function to emit analyzer error events via the event bus.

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
    analyzer_request["api_type"] = "basketorder"

    bus.publish(AnalyzerErrorEvent(
        mode="analyze",
        api_type="basketorder",
        request_data=analyzer_request,
        response_data=error_response,
        error_message=error_message,
        api_key=request_data.get("apikey", ""),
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


def validate_order(order_data: dict[str, Any]) -> tuple[bool, str | None]:
    """
    Validate individual order data

    Args:
        order_data: Order data to validate

    Returns:
        Tuple containing:
        - Success status (bool)
        - Error message (str) or None if validation succeeded
    """
    # Check for missing mandatory fields
    missing_fields = [field for field in REQUIRED_ORDER_FIELDS if field not in order_data]
    if missing_fields:
        return False, f"Missing mandatory field(s): {', '.join(missing_fields)}"

    # Validate exchange
    if order_data.get("exchange") not in VALID_EXCHANGES:
        return False, f"Invalid exchange. Must be one of: {', '.join(VALID_EXCHANGES)}"

    # Convert action to uppercase and validate
    if "action" in order_data:
        order_data["action"] = order_data["action"].upper()
        if order_data["action"] not in VALID_ACTIONS:
            return (
                False,
                f"Invalid action. Must be one of: {', '.join(VALID_ACTIONS)} (case insensitive)",
            )

    # Validate price type
    if "pricetype" in order_data and order_data["pricetype"] not in VALID_PRICE_TYPES:
        return False, f"Invalid price type. Must be one of: {', '.join(VALID_PRICE_TYPES)}"

    # Validate product type
    if "product" in order_data and order_data["product"] not in VALID_PRODUCT_TYPES:
        return False, f"Invalid product type. Must be one of: {', '.join(VALID_PRODUCT_TYPES)}"

    return True, None


#: exchanges where a SELL can open a short that the basket's BUY legs were there to cover
_DERIVATIVE_EXCHANGES = ("NFO", "BFO", "CDS", "BCD", "MCX", "NCO", "NCDEX")
_WITHHELD = (
    "Not sent: a buy in this order was not confirmed filled, and selling without it could leave an "
    "uncovered short. Check the buy, then send the sell again if you still want it."
)


def _hedge_not_accepted(buys: list[dict[str, Any]], results: list[dict[str, Any]]) -> bool:
    """Whether any derivative BUY of the basket is not confirmed accepted (refused, its reply lost, or
    no order id)."""
    wanted = [o.get("symbol") for o in buys if o.get("exchange") in _DERIVATIVE_EXCHANGES]
    accepted = [r.get("symbol") for r in results if leg_accepted(r)]
    return any(accepted.count(symbol) < wanted.count(symbol) for symbol in wanted)


def hedge_filled(order_ids: list[Any], api_key: str | None, auth_token: str, broker: str) -> bool:
    """Whether every one of these BUY orders is shown filled, in the book they were sent to."""

    def status_of(order_id: str) -> str:
        if get_analyze_mode() and not has_own_paper_venue(broker):
            from services.sandbox_service import sandbox_get_order_status

            ok, response, _ = sandbox_get_order_status(
                {"orderid": order_id}, api_key, {"apikey": api_key, "orderid": order_id}
            )
        else:
            from services.orderstatus_service import get_order_status

            ok, response, _ = get_order_status(
                {"orderid": order_id}, api_key=api_key, auth_token=auth_token, broker=broker
            )
        return (response.get("data") or {}).get("order_status", "") if ok else ""

    return all_filled(order_ids, status_of)


def _hedge_unconfirmed(
    buys: list[dict[str, Any]], sells: list[dict[str, Any]], results: list[dict[str, Any]],
    api_key: str | None, auth_token: str, broker: str,
) -> bool:
    """Whether the derivative SELLs of this basket must be withheld: a derivative BUY of it is not
    accepted and filled."""
    if not any(o.get("exchange") in _DERIVATIVE_EXCHANGES for o in sells):
        return False
    if _hedge_not_accepted(buys, results):
        return True
    wanted = {o.get("symbol") for o in buys if o.get("exchange") in _DERIVATIVE_EXCHANGES}
    order_ids = [
        order_id
        for r in results
        if r.get("symbol") in wanted and leg_accepted(r)
        for order_id in r.get("orderids") or [r["orderid"]]
    ]
    return not hedge_filled(order_ids, api_key, auth_token, broker)


def _withheld_row(order: dict[str, Any]) -> dict[str, Any]:
    return {"symbol": order.get("symbol", "Unknown"), "exchange": order.get("exchange", ""),
            "quantity": order.get("quantity"), "not_sent": True,  # never an exit on its way
            "status": "error", "message": _WITHHELD}


def refused_by(status: Any) -> bool:
    """True only for a 4xx answer (a timeout excepted): anything else that is not a success may
    have been placed, so its result row says ``outcome_unknown``."""
    return isinstance(status, int) and 400 <= status < 500 and status != 408


def unknown_mark(sent_ok: bool, status: Any, orderid: Any) -> dict[str, bool]:
    """``outcome_unknown`` for a leg's result row: it may be at the broker, either because the
    reply was lost or no clear refusal, or because a success reply carried no order id."""
    unknown = not orderid if sent_ok else not refused_by(status)
    return {"outcome_unknown": True} if unknown else {}


def place_single_order(
    order_data: dict[str, Any],
    broker_module: Any,
    auth_token: str,
    total_orders: int,
    order_index: int,
    broker: str | None = None,
) -> dict[str, Any]:
    """
    Place a single order (no per-order event emission - summary event emitted at end)

    Args:
        order_data: Order data
        broker_module: Broker module
        auth_token: Authentication token
        total_orders: Total number of orders in the basket
        order_index: Index of the current order

    Returns:
        Order result dictionary
    """
    unanswered: list[str] = []
    try:
        # Place the order
        with watch_for_unanswered_writes() as unanswered:
            res, response_data, order_id = send_freeze_safe(
                broker_module, order_data, auth_token, broker, order_data.get("apikey")
            )

        refused = refused_reply(response_data, order_id)
        definite = refused and not unclear_reply(response_data)
        if res.status == 200 and not refused:
            # No per-order event emission - a summary event is emitted at the end of all orders.
            # exchange/product identify the leg: a basket spans several contracts, so the
            # summary event cannot supply them and subscribers have only this dict to key on.
            return {
                "symbol": order_data["symbol"],
                "exchange": order_data.get("exchange", ""),
                "product": order_data.get("product", ""),
                # Freeze slices share a symbol: the size says which slice this order id is.
                "quantity": order_data.get("quantity"),
                "status": "success",
                "orderid": order_id,
                **(
                    {"orderids": response_data["orderids"]}  # freeze slices
                    if isinstance(response_data, dict) and response_data.get("orderids")
                    else {}
                ),
                **unknown_mark(True, res.status, order_id),
            }
        else:
            message = refusal_reason(response_data) or "Failed to place order"
            if unanswered:
                message = unanswered_message(response_data)
            result = {
                "symbol": order_data["symbol"],
                "status": "error",
                "message": message,
                **unknown_mark(False, 400 if definite else res.status, None),
                **(
                    {"outcome_unknown": True, "orderids": response_data.get("orderids") or []}
                    if partly_sent(response_data)
                    else {}
                ),
            }
            if unanswered:
                result["outcome_unknown"] = True
            return result

    except BrokerBusyError as e:
        # Refused before it was sent: the broker's request queue was longer
        # than a caller may wait under the gthread worker. Never raised under
        # eventlet or the development server.
        logger.warning(f"Basket leg {order_data.get('symbol', 'Unknown')} not sent: {e}")
        return {
            "symbol": order_data.get("symbol", "Unknown"),
            "status": "error",
            "message": str(e),
        }
    except Exception as e:
        logger.exception(f"Error placing order for {order_data.get('symbol', 'Unknown')}: {e}")
        return {
            "symbol": order_data.get("symbol", "Unknown"),
            "status": "error",
            "message": UNANSWERED_ORDER_MESSAGE
            if unanswered
            else "Failed to place order due to internal error",
            "outcome_unknown": True,
        }


@one_destination
def process_basket_order_with_auth(
    basket_data: dict[str, Any], auth_token: str, broker: str, original_data: dict[str, Any]
) -> tuple[bool, dict[str, Any], int]:
    """
    Process a basket order using provided auth token.

    Args:
        basket_data: Validated basket order data
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    basket_request_data = copy.deepcopy(original_data)
    if "apikey" in basket_request_data:
        basket_request_data.pop("apikey", None)

    api_key = basket_data.get("apikey")

    # If in analyze mode, route each order to sandbox (Alpaca: its own paper account)
    analyze = get_analyze_mode()
    sandbox = analyze and not has_own_paper_venue(broker)
    replay_pass = basket_data.get("replay_pass")
    if replay_pass is not None:
        if not sandbox:
            return False, {"status": "error", "message": "A replay basket requires the sandbox."}, 409
        from sandbox.replay_pass import end_previous_pass, stale_pass_refusal

        refusal = stale_pass_refusal(end_previous_pass(), replay_pass)
        if refusal:
            return False, {"status": "error", "message": refusal, "mode": "analyze"}, 409

    if sandbox:
        from services.sandbox_service import sandbox_place_order

        analyze_results = []
        total_orders = len(basket_data["orders"])

        # Sort orders to prioritize BUY orders before SELL orders (same as live mode)
        buy_orders = [
            order for order in basket_data["orders"] if order.get("action", "").upper() == "BUY"
        ]
        sell_orders = [
            order for order in basket_data["orders"] if order.get("action", "").upper() == "SELL"
        ]
        sorted_orders = buy_orders + sell_orders

        # Pre-fetch all quotes in a single multiquotes call instead of
        # N individual REST calls (one per order). This reduces basket
        # order latency from N*300-500ms to ~150ms total.
        quote_cache = {}
        try:
            from services.quotes_service import get_multiquotes

            unique_symbols = {
                (o.get("symbol"), o.get("exchange")) for o in sorted_orders
                if o.get("symbol") and o.get("exchange")
            }
            if unique_symbols:
                symbols_list = [
                    {"symbol": s, "exchange": e} for s, e in unique_symbols
                ]
                success_mq, mq_response, _ = get_multiquotes(
                    symbols=symbols_list, api_key=api_key
                )
                if success_mq and "results" in mq_response:
                    for result in mq_response["results"]:
                        sym = result.get("symbol")
                        exch = result.get("exchange")
                        data = result.get("data")
                        if sym and exch and data:
                            quote_cache[(sym, exch)] = data
                    logger.info(
                        f"Pre-fetched {len(quote_cache)} quotes for sandbox basket order"
                    )
        except Exception as e:
            logger.debug(f"Multiquotes pre-fetch failed, falling back to per-order fetch: {e}")

        unhedged = None
        for i, order in enumerate(sorted_orders):
            if i >= len(buy_orders) and order.get("exchange") in _DERIVATIVE_EXCHANGES:
                if unhedged is None:
                    unhedged = _hedge_unconfirmed(
                        buy_orders, sell_orders, analyze_results, api_key, auth_token, broker
                    )
                if unhedged:
                    analyze_results.append(_withheld_row(order))
                    continue
            # Create order data with common fields from basket order
            order_with_auth = order.copy()
            order_with_auth["apikey"] = api_key
            order_with_auth["strategy"] = basket_data["strategy"]
            if replay_pass is not None:
                # Recheck each leg where the sandbox accepts it, including a mid-basket wrap.
                order_with_auth["replay_pass"] = replay_pass

            # Validate order
            is_valid, error_message = validate_order(order_with_auth)
            if not is_valid:
                analyze_results.append(
                    {
                        "symbol": order.get("symbol", "Unknown"),
                        "status": "error",
                        "message": error_message,
                    }
                )
                continue

            # Look up pre-fetched quote for this symbol
            prefetched = quote_cache.get(
                (order.get("symbol"), order.get("exchange"))
            )

            # Place order in sandbox with pre-fetched quote
            success, response, status_code = sandbox_place_order(
                order_with_auth, api_key, {"apikey": api_key, "order_type": "basket"},
                prefetched_quote=prefetched,
            )

            if success:
                analyze_results.append(
                    {
                        "symbol": order.get("symbol", "Unknown"),
                        "exchange": order.get("exchange", ""),
                        "product": order.get("product", ""),
                        "quantity": order.get("quantity"),
                        "status": "success",
                        "orderid": response.get("orderid"),
                        **(
                            {"orderids": response["orderids"]}  # freeze slices
                            if response.get("orderids")
                            else {}
                        ),
                        "batch_order": True,
                        "is_last_order": i == total_orders - 1,
                    }
                )
            else:
                analyze_results.append(
                    {
                        "symbol": order.get("symbol", "Unknown"),
                        "status": "error",
                        "message": response.get("message", "Order placement failed"),
                        **unknown_mark(False, status_code, None),
                    }
                )

        response_data = {"mode": "analyze", "status": "success", "results": analyze_results}

        # Store complete request data without apikey
        analyzer_request = basket_request_data.copy()
        analyzer_request["api_type"] = "basketorder"

        successful_orders = sum(1 for r in analyze_results if r.get("status") == "success")
        bus.publish(BasketCompletedEvent(
            mode="analyze",
            api_type="basketorder",
            strategy=basket_data.get("strategy", ""),
            results=analyze_results,
            successful=successful_orders,
            total=total_orders,
            request_data=analyzer_request,
            response_data=response_data,
            api_key=basket_data.get("apikey", ""),
        ))

        return True, response_data, 200

    # Checked on the same branch that picks the live pipe, so a mode toggle after the caller's own
    # check cannot turn a confirmed paper basket into real orders.
    if basket_data.get("require_analyze") and not analyze:
        return False, {"status": "error", "message": "Order mode is now LIVE; this basket was confirmed as paper. Nothing was sent."}, 409

    # Live mode - process actual orders
    broker_module = import_broker_module(broker)
    if broker_module is None:
        error_response = {"status": "error", "message": "Broker-specific module not found"}
        bus.publish(OrderFailedEvent(
            mode="live",
            api_type="basketorder",
            request_data=basket_request_data,
            response_data=error_response,
            error_message="Broker-specific module not found",
            api_key=basket_data.get("apikey", ""),
        ))
        return False, error_response, 404

    # Sort orders to prioritize BUY orders before SELL orders
    buy_orders = [
        order for order in basket_data["orders"] if order.get("action", "").upper() == "BUY"
    ]
    sell_orders = [
        order for order in basket_data["orders"] if order.get("action", "").upper() == "SELL"
    ]
    sorted_orders = buy_orders + sell_orders

    total_orders = len(sorted_orders)

    # Prepare all orders with auth fields (BUY first, then SELL)
    orders_with_auth = [
        {**order, "apikey": api_key, "strategy": basket_data["strategy"]}
        for order in sorted_orders
    ]

    # Place orders concurrently in batches of 10 with 1s delay between batches. Every BUY is
    # filled before the first SELL goes out: a short must not reach the broker ahead of,
    # or without, the leg that covers it.
    BATCH_SIZE = 10
    results = []
    bought = len(buy_orders)

    for phase_start, phase_end in ((0, bought), (bought, total_orders)):
        phase = orders_with_auth[phase_start:phase_end]
        if phase_start == bought and _hedge_unconfirmed(
            buy_orders, sell_orders, results, api_key, auth_token, broker
        ):
            results += [_withheld_row(o) for o in phase if o.get("exchange") in _DERIVATIVE_EXCHANGES]
            phase = [o for o in phase if o.get("exchange") not in _DERIVATIVE_EXCHANGES]

        for batch_start in range(0, len(phase), BATCH_SIZE):
            if batch_start > 0 or (phase_start and bought):
                time.sleep(1.0)  # Rate limit delay between batches

            batch = phase[batch_start : batch_start + BATCH_SIZE]

            with ThreadPoolExecutor(max_workers=len(batch)) as executor:
                future_to_order = {
                    executor.submit(
                        # The reduce-only proof, if any, goes with the thread.
                        copy_context().run,
                        place_single_order, order_data, broker_module, auth_token, total_orders,
                        phase_start + batch_start + idx, broker,
                    ): order_data
                    for idx, order_data in enumerate(batch)
                }

                for future in as_completed(future_to_order):
                    result = future.result()
                    if result:
                        results.append(result)

    # Log the basket order results
    response_data = {"status": "success", "results": results}

    successful_orders = sum(1 for r in results if r.get("status") == "success")
    bus.publish(BasketCompletedEvent(
        mode="live",
        api_type="basketorder",
        strategy=basket_data.get("strategy", ""),
        results=results,
        successful=successful_orders,
        total=len(results),
        request_data=basket_request_data,
        response_data=response_data,
        api_key=original_data.get("apikey", ""),
    ))

    return True, response_data, 200


def place_basket_order(
    basket_data: dict[str, Any],
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Place a basket of orders.
    Supports both API-based authentication and direct internal calls.

    Args:
        basket_data: Basket order data containing orders and strategy
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    original_data = copy.deepcopy(basket_data)
    if api_key:
        original_data["apikey"] = api_key

    # Add API key to basket data if provided (needed for validation)
    if api_key:
        basket_data["apikey"] = api_key

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        # Check if order should be routed to Action Center (semi-auto mode)
        from services.order_router_service import (
            OrderMode,
            hold_for_approval,
            order_mode_for_api_key,
        )

        # A basket confirmed as live stays live (Trade D729): refused once the switch reads Sandbox, and what
        # is queued or sent below is pinned to live so a later flip is refused too.
        live_only = basket_data.get("require_live") is True
        if live_only and (refused := mode_change_refusal(False)):
            return False, {"status": "error", "message": refused}, 409

        def live_pin():
            return analyze_mode_pinned(False) if live_only else contextlib.nullcontext()

        # Semi-auto queues everything except a stop-loss exit that is proven reduce-only below.
        stop_loss = (
            basket_data.get("stop_loss_exit") is True
            and order_mode_for_api_key(api_key) is OrderMode.SEMI_AUTO
        )
        if not stop_loss:
            with live_pin():
                held = hold_for_approval(api_key, original_data, "basketorder")
            if held is not None:
                return held

        AUTH_TOKEN, broker_name = get_auth_token_broker(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        def send(paper_only: bool = False):
            data = {**basket_data, "require_analyze": True} if paper_only else basket_data
            with live_pin():
                return process_basket_order_with_auth(data, AUTH_TOKEN, broker_name, original_data)

        # The app's manual close (Trade D717) passes no risk limit because it only closes, so that is proven here:
        # a repeat sent before the position book moved would otherwise open the other side.
        must_close = basket_data.get("require_reduce_only") is True
        if not stop_loss and not must_close:
            return send()

        from database.auth_db import verify_api_key
        from services.reduce_only_service import send_reduce_only

        refused, result = send_reduce_only(
            basket_data.get("orders") or [],
            verify_api_key(api_key),
            api_key,
            AUTH_TOKEN,
            broker_name,
            send,
            expected=False if live_only else None,
        )
        if refused:
            what = "Stop-loss exit not sent without approval" if stop_loss else "Close not sent"
            logger.warning("%s: %s", what, refused)
            # A 4xx on purpose: the caller must know that nothing was sent.
            return (
                False,
                {
                    "status": "error",
                    "error_code": "stop_loss_not_verified" if stop_loss else "close_not_verified",
                    "message": f"{what}: {refused}",
                },
                409,
            )
        return result

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return process_basket_order_with_auth(basket_data, auth_token, broker, original_data)

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400
