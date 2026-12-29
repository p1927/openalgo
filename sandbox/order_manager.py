# sandbox/order_manager.py
"""
Order Manager - Handles sandbox order placement and validation

Features:
- Order validation (symbol, quantity, price, etc.)
- Margin checking before order placement
- Order placement with unique order IDs
- Order modification and cancellation
- Support for all order types: MARKET, LIMIT, SL, SL-M
"""

import os
import sys
import threading
import time
import uuid
from datetime import datetime
from decimal import Decimal

import pytz
from sqlalchemy import null, update

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.sandbox_db import SandboxOrders, SandboxPositions, SandboxTrades, db_session
from database.symbol import SymToken
from database.token_db import get_symbol_info
from sandbox.fund_manager import FundManager
from sandbox.position_locks import holds_position_lock
from sandbox.position_manager import expired_contract_refusal
from sandbox.replay_pass import FALLBACK, end_previous_pass, gtt_stamp, held_contract_refusal
from sandbox.session_boundary import IST
from utils.constants import VALID_EXCHANGES
from utils.logging import get_logger
from utils.symbol_utils import is_future, is_option

logger = get_logger(__name__)

#: Statuses an order can still be modified or cancelled from. Both are
#: conditional UPDATEs on this set, as the engine's fill claim is, so a fill,
#: a cancel and a modify can never all act on the same resting order.
_PENDING_STATUSES = ("open", "trigger pending")


def api_order_status(status):
    """The order_status the order book and order status endpoints report.

    An SL or SL-M order waiting for its trigger is held as "trigger pending":
    the execution engine needs the distinction, and the order-update stream
    reports it (docs/prompt/websockets-format.md). The REST endpoints report
    it as "open", as they did before 2.0.1.6 and as Zerodha's order book
    does, because strategies built on the API treat "open" as the working
    state and test in analyzer mode before going live.
    """
    return "open" if status == "trigger pending" else status


# The last order id this process issued, as its IST day and eight-digit
# sequence. Process-wide, not per OrderManager: every request builds its own
# manager, and the id has to be unique across all of them. The lock covers
# only this bookkeeping; like the other sandbox locks it is green under
# eventlet, where real threads reach sandbox code through run_on_hub.
_order_id_lock = threading.Lock()
_last_order_day = None
_last_order_seq = -1


def exchange_rule_refusal(symbol, exchange, *prices):
    """Why the exchange would refuse an order on this symbol at these prices (a falsy price is none), else
    None: an index is not tradable (Trade D679), a price is a multiple of the tick size (Trade D679)."""
    if str(exchange).upper().endswith("_INDEX"):
        return f"{symbol} is an index and cannot be traded: order its future or option"
    info = get_symbol_info(symbol, str(exchange).upper())
    size = getattr(info, "tick_size", None)
    tick = Decimal(str(size)) if size and size > 0 else None
    if tick:
        for price in prices:
            # 6 places: float noise from a computed price is not off the tick
            if price and Decimal(str(round(float(price), 6))) % tick:
                return f"Price {float(price):g} is not a multiple of the tick size {float(tick):g}"
    return None


def _order_position(manager, order_data, *args, **kwargs):
    """The position an order acts on, or None when the order does not name one."""
    try:
        symbol = order_data["symbol"]
        exchange = order_data["exchange"]
        product = order_data["product"]
    except (KeyError, TypeError):
        return None
    if not symbol or not isinstance(exchange, str) or not isinstance(product, str):
        return None
    return (manager.user_id, exchange, symbol, product)


class OrderManager:
    """Manages sandbox orders for sandbox mode"""

    def __init__(self, user_id):
        self.user_id = user_id
        self.fund_manager = FundManager(user_id)

    # Held from the first read of the position (the CNC sell check, the margin
    # netting) through the order's commit and any immediate fill, so a second
    # order on the same position decides on what this one left behind.
    @holds_position_lock(_order_position)
    def place_order(self, order_data, prefetched_quote=None):
        """
        Place a new order in sandbox mode

        Args:
            order_data: dict containing order parameters
                - symbol: str
                - exchange: str
                - action: str (BUY/SELL)
                - quantity: int
                - price: float (optional for MARKET orders)
                - trigger_price: float (optional for SL orders)
                - price_type: str (MARKET/LIMIT/SL/SL-M)
                - product: str (CNC/NRML/MIS)
                - strategy: str (optional)
            prefetched_quote: dict (optional) pre-fetched quote from multiquotes
                batch call, avoids per-order REST API calls in basket orders

        Returns:
            tuple: (success: bool, response: dict, status_code: int)
        """
        from sandbox.execution_engine import quote_looks_stale

        try:
            # Validate order data
            is_valid, validation_msg = self._validate_order(order_data)
            if not is_valid:
                return False, {"status": "error", "message": validation_msg, "mode": "analyze"}, 400

            # Extract order parameters
            symbol = order_data["symbol"]
            exchange = order_data["exchange"].upper()
            action = order_data["action"].upper()
            quantity = int(order_data["quantity"])
            price = Decimal(str(order_data.get("price", 0))) if order_data.get("price") else None
            trigger_price = (
                Decimal(str(order_data.get("trigger_price", 0)))
                if order_data.get("trigger_price")
                else None
            )
            price_type = order_data["price_type"].upper()
            product = order_data["product"].upper()
            strategy = order_data.get("strategy", "")

            # Drop fields that don't apply to this price_type so stale values from
            # the form (e.g. a leftover trigger_price after switching SL-M -> LIMIT)
            # cannot be stored or shown back in the orderbook.
            #   MARKET -> no price, no trigger
            #   LIMIT  -> price only
            #   SL     -> price + trigger
            #   SL-M   -> trigger only
            if price_type in ("MARKET", "SL-M"):
                price = None
            if price_type in ("MARKET", "LIMIT"):
                trigger_price = None

            refusal = expired_contract_refusal(symbol, exchange)
            if refusal:
                return False, {"status": "error", "message": refusal, "mode": "analyze"}, 400

            # Before this order exists, so it is never taken for one of the earlier pass
            run_id = end_previous_pass()
            leg_id = order_data.get("gtt_leg_id")
            replay_run_id = run_id
            if leg_id:
                # An explicit GTT's child keeps its pass (ended: cancelled unfilled). One fired in
                # live market time is a live order, even if the fallback made the GTT.
                stamp = gtt_stamp(leg_id)
                replay_run_id = None if stamp == FALLBACK and run_id is None else stamp
            # Against the pass running now: nothing is refused in live market time
            refusal = held_contract_refusal(run_id, self.user_id, symbol, exchange, product)
            if refusal:
                return False, {"status": "error", "message": refusal, "mode": "analyze"}, 400

            # Get symbol info for lot size validation (from cache)
            symbol_obj = get_symbol_info(symbol, exchange)
            if not symbol_obj:
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Symbol {symbol} not found on {exchange}",
                        "mode": "analyze",
                    },
                    400,
                )

            # Validate lot size for F&O
            if exchange in ["NFO", "BFO", "CDS", "BCD", "MCX", "NCDEX", "CRYPTO"]:
                lot_size = symbol_obj.lotsize or 1
                if quantity % lot_size != 0:
                    return (
                        False,
                        {
                            "status": "error",
                            "message": f"Quantity must be in multiples of lot size {lot_size}",
                            "mode": "analyze",
                        },
                        400,
                    )

            from broker.stock_simulator.api.expiry_reference import expiry_reference_now

            # Validate MIS orders - reject if after square-off time but before market open
            # Exception: Allow orders that reduce/close existing positions
            if product == "MIS":
                from datetime import time as dt_time

                from sandbox.squareoff_manager import SquareOffManager

                som = SquareOffManager()
                square_off_time = som.square_off_times.get(exchange)

                if square_off_time:
                    # The replay clock under stock_simulator, else the wall clock.
                    current_time = expiry_reference_now().time()

                    # Market opens at 9:00 AM IST
                    market_open_time = dt_time(9, 0)

                    # Check if we're in the blocked period
                    # Two scenarios:
                    # 1. After square-off time same day: e.g., 15:20 (after 15:15 square-off)
                    # 2. Before market open next day: e.g., 02:00 (before 09:00 market open)
                    is_blocked = False
                    if current_time >= square_off_time:
                        # After square-off time - block until next day
                        is_blocked = True
                    elif current_time < market_open_time:
                        # Before market open - still blocked from yesterday
                        is_blocked = True

                    if is_blocked:
                        # Check if this order will reduce/close an existing OPEN position
                        existing_position = (
                            SandboxPositions.query.filter_by(
                                user_id=self.user_id,
                                symbol=symbol,
                                exchange=exchange,
                                product=product,
                            )
                            .filter(SandboxPositions.quantity != 0)
                            .first()
                        )

                        # Allow if reducing existing position
                        # BUY reduces short position (negative qty), SELL reduces long position (positive qty)
                        is_reducing = False
                        if existing_position:
                            if action == "BUY" and existing_position.quantity < 0:
                                is_reducing = True  # Covering short
                            elif action == "SELL" and existing_position.quantity > 0:
                                is_reducing = True  # Closing long

                        # Block only if opening/increasing position, allow if closing/reducing
                        if not is_reducing:
                            return (
                                False,
                                {
                                    "status": "error",
                                    "message": f"MIS orders cannot be placed after square-off time ({square_off_time.strftime('%H:%M')} IST). Trading resumes at 09:00 AM IST.",
                                    "mode": "analyze",
                                },
                                400,
                            )

            # Track validation for CNC SELL orders
            cnc_sell_rejection_reason = None

            # Validate SELL orders based on product type
            # CNC (delivery) requires existing positions/holdings, MIS (intraday) allows short selling
            if action == "SELL":
                if product == "CNC":
                    cnc_sell_rejection_reason = self._cnc_sell_rejection(symbol, exchange, product, quantity)
                elif product == "MIS":
                    # MIS allows short selling (negative positions) since it's intraday
                    logger.info(f"MIS SELL order: {symbol} - Short selling allowed for intraday")

            # Determine price for margin calculation based on order type
            margin_calculation_price = None
            cached_quote = None  # Cache quote for reuse in immediate execution
            trigger_price_met = False  # Set below for SL/SL-M; decides initial order_status

            # Check for existing position early (needed for fallback pricing)
            temp_existing_position = SandboxPositions.query.filter_by(
                user_id=self.user_id, symbol=symbol, exchange=exchange, product=product
            ).first()

            if price_type == "MARKET":
                # For MARKET orders, fetch current LTP for margin calculation
                # We need a valid price - reject order if unavailable (no hardcoded fallback)
                quote_fetch_success = False

                # Attempt 0: Use pre-fetched quote from batch call (basket orders)
                if prefetched_quote and prefetched_quote.get("ltp"):
                    try:
                        ltp_val = Decimal(str(prefetched_quote["ltp"]))
                        if ltp_val > 0:
                            margin_calculation_price = ltp_val
                            cached_quote = prefetched_quote
                            logger.debug(
                                f"Using pre-fetched LTP {margin_calculation_price} for MARKET order margin calculation"
                            )
                            quote_fetch_success = True
                    except Exception as e:
                        logger.debug(f"Pre-fetched quote unusable: {e}")

                # Attempt 1: Fetch live quote with retry
                if not quote_fetch_success:
                    for attempt in range(3):
                        try:
                            from sandbox.execution_engine import ExecutionEngine

                            engine = ExecutionEngine()
                            quote = engine._fetch_quote(symbol, exchange)
                            if quote and quote.get("ltp") and Decimal(str(quote["ltp"])) > 0:
                                margin_calculation_price = Decimal(str(quote["ltp"]))
                                cached_quote = quote  # Cache for immediate execution
                                logger.debug(
                                    f"Using LTP {margin_calculation_price} for MARKET order margin calculation"
                                )
                                quote_fetch_success = True
                                break
                        except Exception as e:
                            logger.debug(f"Quote fetch attempt {attempt + 1} failed: {e}")

                        # Wait before retry (0.3s, 0.6s, 0.9s)
                        if attempt < 2:
                            time.sleep(0.3 * (attempt + 1))

                # Attempt 2: Use position's last known LTP as fallback
                if not quote_fetch_success:
                    if (
                        temp_existing_position
                        and temp_existing_position.ltp
                        and temp_existing_position.ltp > 0
                    ):
                        margin_calculation_price = temp_existing_position.ltp
                        logger.warning(
                            f"Quote fetch failed, using last known price {margin_calculation_price} for {symbol}"
                        )
                        quote_fetch_success = True

                # Attempt 3: Reject order if no valid price available
                if not quote_fetch_success:
                    logger.error(
                        f"Cannot place MARKET order for {symbol} - unable to fetch current price"
                    )
                    return (
                        False,
                        {
                            "status": "error",
                            "message": f"Cannot place MARKET order for {symbol} - unable to fetch current price. Please try again later or use LIMIT order with a specific price.",
                            "mode": "analyze",
                        },
                        400,
                    )

            elif price_type == "LIMIT":
                # For LIMIT orders, use the limit price for margin calculation
                margin_calculation_price = price
                logger.debug(f"Using LIMIT price {margin_calculation_price} for margin calculation")

                # Fetch current LTP to check if this LIMIT order is marketable
                # Marketable = can be executed immediately at market price
                # Use pre-fetched quote if available, otherwise REST API with retry
                marketability_checked = False

                if prefetched_quote and prefetched_quote.get("ltp"):
                    try:
                        current_ltp = Decimal(str(prefetched_quote["ltp"]))
                        if current_ltp > 0:
                            if (action == "BUY" and current_ltp <= price) or (
                                action == "SELL" and current_ltp >= price
                            ):
                                cached_quote = prefetched_quote
                                logger.info(
                                    f"LIMIT order is marketable (pre-fetched): {action} limit={price}, LTP={current_ltp}"
                                )
                            marketability_checked = True
                    except Exception as e:
                        logger.debug(f"Pre-fetched marketability check failed: {e}")

                if not marketability_checked:
                    for attempt in range(3):
                        try:
                            from sandbox.execution_engine import ExecutionEngine

                            engine = ExecutionEngine()
                            quote = engine._fetch_quote(symbol, exchange)
                            if quote and quote.get("ltp") and Decimal(str(quote["ltp"])) > 0:
                                current_ltp = Decimal(str(quote["ltp"]))
                                if (action == "BUY" and current_ltp <= price) or (
                                    action == "SELL" and current_ltp >= price
                                ):
                                    cached_quote = quote
                                    logger.info(
                                        f"LIMIT order is marketable: {action} limit={price}, LTP={current_ltp}"
                                    )
                                break
                        except Exception as e:
                            logger.debug(f"Marketability check attempt {attempt + 1} failed: {e}")

                        if attempt < 2:
                            time.sleep(0.3 * (attempt + 1))

            elif price_type in ["SL", "SL-M"]:
                # For SL/SL-M orders, use trigger price for margin calculation
                # This represents the worst-case price at which order will be triggered
                margin_calculation_price = trigger_price
                logger.debug(
                    f"Using trigger price {margin_calculation_price} for {price_type} order margin calculation"
                )

                # Fetch current LTP to check if trigger is already met
                # If so, execute immediately instead of waiting for next tick
                # Use pre-fetched quote if available, otherwise REST API with retry
                #
                # trigger_price_met is tracked separately from cached_quote: on a
                # real exchange an SL/SL-M order rests in a distinct Stop-Loss
                # order book until the trigger price is touched, reported back as
                # order_status "trigger pending" (not "open" - that's reserved for
                # an order actually resting in the regular/normal book). cached_quote
                # only gets set when the order is immediately fillable (SL-M: trigger
                # met; SL: trigger AND limit both met) - trigger_price_met also
                # covers the case where the trigger fired but the limit didn't, which
                # should start the order as "open" (live in the book, unfilled)
                # rather than "trigger pending" (not in the book at all yet).
                trigger_checked = False
                trigger_price_met = False

                if prefetched_quote and prefetched_quote.get("ltp"):
                    try:
                        current_ltp = Decimal(str(prefetched_quote["ltp"]))
                        if current_ltp > 0 and not quote_looks_stale(prefetched_quote):
                            trigger_met = False
                            if action == "BUY" and current_ltp >= trigger_price:
                                trigger_met = True
                            elif action == "SELL" and current_ltp <= trigger_price:
                                trigger_met = True

                            if trigger_met:
                                trigger_price_met = True
                                if price_type == "SL-M":
                                    cached_quote = prefetched_quote
                                    logger.info(
                                        f"SL-M trigger already met (pre-fetched): {action} trigger={trigger_price}, LTP={current_ltp}"
                                    )
                                elif price_type == "SL":
                                    if (action == "BUY" and current_ltp <= price) or (
                                        action == "SELL" and current_ltp >= price
                                    ):
                                        cached_quote = prefetched_quote
                                        logger.info(
                                            f"SL trigger+limit already met (pre-fetched): {action} trigger={trigger_price}, limit={price}, LTP={current_ltp}"
                                        )
                            trigger_checked = True
                    except Exception as e:
                        logger.debug(f"Pre-fetched SL trigger check failed: {e}")

                if not trigger_checked:
                    for attempt in range(3):
                        try:
                            from sandbox.execution_engine import ExecutionEngine

                            engine = ExecutionEngine()
                            quote = engine._fetch_quote(symbol, exchange)
                            if quote and quote.get("ltp") and Decimal(str(quote["ltp"])) > 0:
                                current_ltp = Decimal(str(quote["ltp"]))
                                trigger_met = False
                                if quote_looks_stale(quote):
                                    break  # no recent print: it rests until one arrives

                                if action == "BUY" and current_ltp >= trigger_price:
                                    trigger_met = True
                                elif action == "SELL" and current_ltp <= trigger_price:
                                    trigger_met = True

                                if trigger_met:
                                    trigger_price_met = True
                                    if price_type == "SL-M":
                                        cached_quote = quote
                                        logger.info(
                                            f"SL-M order trigger already met: {action} trigger={trigger_price}, LTP={current_ltp}"
                                        )
                                    elif price_type == "SL":
                                        if (action == "BUY" and current_ltp <= price) or (
                                            action == "SELL" and current_ltp >= price
                                        ):
                                            cached_quote = quote
                                            logger.info(
                                                f"SL order trigger+limit already met: {action} trigger={trigger_price}, limit={price}, LTP={current_ltp}"
                                            )
                                break
                        except Exception as e:
                            logger.debug(f"SL trigger check attempt {attempt + 1} failed: {e}")

                        if attempt < 2:
                            time.sleep(0.3 * (attempt + 1))

            # Validate that we have a valid price for margin calculation
            if not margin_calculation_price or margin_calculation_price <= 0:
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Invalid price for margin calculation. Please provide valid price/trigger_price for {price_type} order",
                        "mode": "analyze",
                    },
                    400,
                )

            actual_margin_to_block, margin_msg = self._margin_to_block(
                symbol, exchange, action, product, quantity, margin_calculation_price
            )
            if actual_margin_to_block is None:
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Unable to calculate margin: {margin_msg}",
                        "mode": "analyze",
                    },
                    400,
                )

            # Block margin for new exposure only. Staged, not committed: the margin
            # lands in the order's own commit below, or not at all.
            if actual_margin_to_block > 0:
                success, block_msg = self._check_and_stage_margin(
                    actual_margin_to_block, f"Order: {symbol} {action} {quantity}"
                )
                if not success:
                    db_session.rollback()
                    return (
                        False,
                        {"status": "error", "message": block_msg, "mode": "analyze"},
                        400,
                    )
                logger.info(
                    f"Blocked margin ₹{actual_margin_to_block} for {symbol} {action} {quantity} order"
                )

            # Generate unique order ID
            orderid = self._generate_order_id()

            # Check if order should be rejected (CNC SELL validation failed)
            if cnc_sell_rejection_reason:
                # Create rejected order for audit trail
                # For MARKET orders, store the LTP we used for margin calculation as reference price
                order_price_to_store = margin_calculation_price if price_type == "MARKET" else price

                order = SandboxOrders(
                    orderid=orderid,
                    replay_run_id=replay_run_id,
                    user_id=self.user_id,
                    strategy=strategy,
                    symbol=symbol,
                    exchange=exchange,
                    action=action,
                    quantity=quantity,
                    price=order_price_to_store,
                    trigger_price=trigger_price,
                    price_type=price_type,
                    product=product,
                    order_status="rejected",
                    average_price=None,
                    filled_quantity=0,
                    pending_quantity=0,
                    rejection_reason=cnc_sell_rejection_reason,
                    margin_blocked=Decimal("0"),  # Rejected orders never release margin
                    # Deliberately NOT correlated to the GTT leg. The column is
                    # unique and recovery reads it as proof the GTT fired, so a
                    # rejected attempt claiming it would both mark the GTT
                    # triggered and permanently block that leg from ever
                    # ordering again. Rejections are audited via the order's own
                    # strategy/rejection_reason instead.
                    order_timestamp=datetime.now(pytz.timezone("Asia/Kolkata")),
                )

                db_session.add(order)
                db_session.commit()

                logger.info(
                    f"Order rejected: {orderid} - {symbol} {action} {quantity} - Reason: {cnc_sell_rejection_reason}"
                )

                self._publish_order_update_event(
                    order, order_status="rejected", rejection_reason=cnc_sell_rejection_reason
                )

                return (
                    False,
                    {
                        "status": "error",
                        "orderid": orderid,
                        "message": cnc_sell_rejection_reason,
                        "mode": "analyze",
                    },
                    400,
                )

            # Create order record (for accepted orders)
            # For MARKET orders, store the LTP we used for margin calculation as reference price
            order_price_to_store = margin_calculation_price if price_type == "MARKET" else price

            # SL/SL-M orders whose trigger hasn't fired yet start life resting in
            # the exchange's Stop-Loss order book, not the regular order book -
            # mirrored here as "trigger pending" rather than "open" (matches the
            # live broker vocabulary in broker/zerodha/streaming/
            # zerodha_order_adapter.py's _STATUS_MAP and docs/api/
            # websocket-streaming/order-updates.md). An SL/SL-M order whose
            # trigger was already met at placement time (trigger_price_met) skips
            # this state entirely, exactly like a real exchange releasing it from
            # the SL book immediately - it starts "open" same as today.
            initial_order_status = "open"
            if price_type in ("SL", "SL-M") and not trigger_price_met:
                initial_order_status = "trigger pending"

            order = SandboxOrders(
                orderid=orderid,
                replay_run_id=replay_run_id,
                user_id=self.user_id,
                strategy=strategy,
                symbol=symbol,
                exchange=exchange,
                action=action,
                quantity=quantity,
                price=order_price_to_store,
                trigger_price=trigger_price,
                price_type=price_type,
                product=product,
                order_status=initial_order_status,
                average_price=None,
                filled_quantity=0,
                pending_quantity=quantity,
                rejection_reason=None,
                # NULL is an explicit zero reservation; migrated legacy rows
                # have 0.00 and still use the recalculation fallback.
                # Use SQL NULL explicitly so the mapped Python default does not
                # replace the zero-reservation sentinel with 0.00.
                margin_blocked=(
                    actual_margin_to_block if actual_margin_to_block > 0 else null()
                ),
                gtt_leg_id=order_data.get("gtt_leg_id"),
                broker_timestamp=expiry_reference_now().astimezone(IST),
                order_timestamp=datetime.now(pytz.timezone("Asia/Kolkata")),
            )

            db_session.add(order)
            db_session.commit()

            logger.info(f"Order placed: {orderid} - {symbol} {action} {quantity} @ {price_type}")

            # Announce the accepted order on the real-time order-update stream,
            # matching live-broker behaviour — brokers push an "open" (or
            # "trigger pending" for SL/SL-M) event when an order enters their
            # OMS. MARKET / marketable orders will follow up with "complete"
            # moments later, exactly like a live feed does.
            self._publish_order_update_event(order, order_status=initial_order_status)

            # Execute orders immediately when conditions are already met
            # MARKET: always immediate, LIMIT: if marketable, SL/SL-M: if trigger already met
            # This must happen BEFORE notifying the WebSocket engine to prevent
            # duplicate execution (WebSocket tick arriving before immediate execution completes)
            if price_type == "MARKET" or (cached_quote and price_type in ["LIMIT", "SL", "SL-M"]):
                try:
                    from sandbox.execution_engine import ExecutionEngine

                    exec_engine = ExecutionEngine()

                    # Stale-quote guard (issue #1638): if the quote's LTP
                    # contradicts its own day OHLC, skip the immediate fill and
                    # leave the order open -- the WebSocket/polling engines will
                    # fill it once a coherent quote arrives. MARKET orders get
                    # the same guard inside _process_order; this covers the
                    # marketable LIMIT / SL / SL-M branches below, which call
                    # _execute_order directly.
                    if cached_quote and quote_looks_stale(cached_quote):
                        logger.warning(
                            f"Deferring immediate execution of {orderid} ({symbol}): quote LTP "
                            f"{cached_quote.get('ltp')} is stale (no recent print, or outside its day range "
                            f"[{cached_quote.get('low')}, {cached_quote.get('high')}], issue #1638)"
                        )
                        cached_quote = None

                    # Use cached quote from earlier check (already fetched above)
                    if cached_quote:
                        ltp = Decimal(str(cached_quote.get("ltp", 0)))

                        if price_type == "LIMIT":
                            # Marketable LIMIT: fill at LTP (market price), not limit price
                            # In real exchanges, a marketable limit order gets price improvement
                            # e.g., BUY LIMIT 1500, LTP 1417 → fills at 1417
                            if ltp > 0:
                                exec_engine._execute_order(order, ltp)
                                logger.info(
                                    f"Marketable limit order {orderid} executed at LTP {ltp} (limit was {price})"
                                )
                            else:
                                logger.warning(
                                    f"Invalid LTP in cached quote for {symbol}, order remains open"
                                )
                        elif price_type == "SL":
                            # SL with trigger and limit already met: execute at LTP
                            if ltp > 0:
                                exec_engine._execute_order(order, ltp)
                                logger.info(
                                    f"{price_type} order {orderid} executed at LTP {ltp} (trigger already met)"
                                )
                            else:
                                logger.warning(
                                    f"Invalid LTP in cached quote for {symbol}, order remains open"
                                )
                        else:
                            # MARKET, or SL-M with its trigger met: process normally (bid/ask or LTP)
                            exec_engine._process_order(order, cached_quote)
                            logger.info(f"{price_type} order {orderid} executed immediately")
                    else:
                        logger.warning(
                            f"Could not fetch quote for {symbol} on {exchange}, order remains open"
                        )
                except Exception as e:
                    logger.exception(f"Error executing order immediately: {e}")
                    # Order remains in 'open' status if execution fails

            # Only notify WebSocket execution engine for orders that are STILL
            # pending (open or trigger pending - not already executed
            # immediately above). This prevents the WebSocket engine from
            # re-executing an already completed order, while still tick-monitoring
            # trigger-pending SL/SL-M orders for their trigger price.
            db_session.refresh(order)
            if order.order_status in ("open", "trigger pending"):
                from sandbox.replay_range import note_resting

                note_resting(order)
                try:
                    from sandbox.websocket_execution_engine import (
                        is_websocket_execution_engine_running,
                        peek_websocket_execution_engine,
                    )

                    if is_websocket_execution_engine_running():
                        # peek: an engine stopped since the check is not
                        # recreated just to be told about this order.
                        ws_engine = peek_websocket_execution_engine()
                        if ws_engine is not None:
                            ws_engine.notify_order_placed(order)
                except Exception as e:
                    logger.debug(f"WebSocket execution engine notification skipped: {e}")

            return True, {"status": "success", "orderid": orderid, "mode": "analyze"}, 200

        except Exception as e:
            db_session.rollback()
            logger.exception(f"Error placing order: {e}")
            return (
                False,
                {"status": "error", "message": f"Error placing order: {str(e)}", "mode": "analyze"},
                500,
            )

    def _waiting_quantity(self, symbol, exchange, action, product, exclude_orderid=None):
        """Quantity of `action` MARKET orders accepted but not filled: already on its way to the position."""
        from sandbox.position_manager import resting_market_orders

        return sum(
            o.quantity
            for o in resting_market_orders(self.user_id, symbol, exchange, product)
            if o.action == action and o.orderid != exclude_orderid
        )

    def _cnc_sell_rejection(self, symbol, exchange, product, quantity, exclude_orderid=None):
        """Why a CNC SELL of `quantity` cannot be accepted (nothing / not enough to sell), else None."""
        existing_position = SandboxPositions.query.filter_by(
            user_id=self.user_id, symbol=symbol, exchange=exchange, product=product
        ).first()
        # Check holdings (T+1 settled positions)
        from database.sandbox_db import SandboxHoldings

        existing_holdings = SandboxHoldings.query.filter_by(
            user_id=self.user_id, symbol=symbol, exchange=exchange
        ).first()

        # SIGNED on purpose. A CNC sell now leaves a negative day position until T+1
        # reduces the holding, so the holding still reads at full quantity for the rest
        # of the session. Counting only positive positions would let the same shares be
        # sold repeatedly: hold 70, sell 10 (position -10, holding still 70), and a
        # naive check would offer 70 more.
        position_qty = existing_position.quantity if existing_position else 0
        holdings_qty = (
            existing_holdings.quantity
            if existing_holdings and existing_holdings.quantity > 0
            else 0
        )
        waiting = self._waiting_quantity(symbol, exchange, "SELL", product, exclude_orderid)
        total_available = position_qty + holdings_qty - waiting

        if total_available <= 0:
            return f"Cannot sell {symbol} in CNC. No positions or holdings available. CNC (delivery) requires existing shares. Use MIS for intraday short selling."
        if quantity > total_available:
            return f"Cannot sell {quantity} shares of {symbol} in CNC. Only {total_available} shares available (Position: {position_qty}, Holdings: {holdings_qty}, Waiting to sell: {waiting})"
        logger.info(
            f"CNC SELL validation passed: {symbol} - Available: {total_available} (Pos: {position_qty}, Hold: {holdings_qty}), Requested: {quantity}"
        )
        return None

    def _margin_to_block(self, symbol, exchange, action, product, quantity, price, exclude_orderid=None):
        """(margin an order must reserve, None), or (None, reason) when it cannot be priced. Only new
        exposure is reserved: nothing for the part that reduces an open position, and nothing for a CNC
        SELL of owned shares (so the order never claims margin that was not taken)."""
        margin_required, margin_msg = self.fund_manager.calculate_margin_required(
            symbol, exchange, product, quantity, price, action
        )
        if margin_required is None:
            return None, margin_msg

        if (
            action == "SELL"
            and product == "CNC"
            and not is_option(symbol, exchange)
            and not is_future(symbol, exchange)
        ):
            return Decimal("0"), None

        existing_position = SandboxPositions.query.filter_by(
            user_id=self.user_id, symbol=symbol, exchange=exchange, product=product
        ).first()
        if existing_position and existing_position.quantity != 0:
            # Check if order is opposite to position direction
            if (existing_position.quantity > 0 and action == "SELL") or (
                existing_position.quantity < 0 and action == "BUY"
            ):
                # A close still waiting for a price has spoken for that much of the position.
                waiting = self._waiting_quantity(symbol, exchange, action, product, exclude_orderid)
                existing_qty = max(abs(existing_position.quantity) - waiting, 0)
                if quantity <= existing_qty:
                    logger.info("Order will reduce position - no margin required")
                    return Decimal("0"), None
                # Order will reverse position - only block margin for excess quantity
                excess_qty = quantity - existing_qty
                return self.fund_manager.calculate_margin_required(
                    symbol, exchange, product, excess_qty, price, action
                )
        return margin_required, None

    def _check_and_stage_margin(self, amount, description):
        """Stage a block of `amount` if the account has it: (True, message) or (False, reason)."""
        can_trade, message = self.fund_manager.check_margin_available(amount)
        if not can_trade:
            return False, message
        return self.fund_manager.stage_margin_delta(amount, description)

    def modify_order(self, orderid, new_data):
        """
        Modify an existing open order

        Args:
            orderid: str - Order ID to modify
            new_data: dict - New order parameters (quantity, price, trigger_price)

        Returns:
            tuple: (success: bool, response: dict, status_code: int)
        """
        try:
            # Get existing order
            order = SandboxOrders.query.filter_by(orderid=orderid, user_id=self.user_id).first()

            if not order:
                return (
                    False,
                    {"status": "error", "message": f"Order {orderid} not found", "mode": "analyze"},
                    404,
                )

            # Orders resting in the exchange's regular book (open) or its
            # Stop-Loss book (trigger pending) can both be modified on a real
            # exchange - only a terminal status (complete/cancelled/rejected)
            # blocks it.
            if order.order_status not in ("open", "trigger pending"):
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Cannot modify order in {order.order_status} status",
                        "mode": "analyze",
                    },
                    400,
                )

            # Work out the new parameters. Nothing is written until all of them
            # are valid, and then only while the order is still pending.
            changes = {}
            if "quantity" in new_data:
                new_quantity = int(new_data["quantity"])
                if new_quantity <= 0:
                    return (
                        False,
                        {"status": "error", "message": "Quantity must be positive", "mode": "analyze"},
                        400,
                    )
                # Validate lot size (from cache)
                symbol_obj = get_symbol_info(order.symbol, order.exchange)
                if symbol_obj and order.exchange in [
                    "NFO",
                    "BFO",
                    "CDS",
                    "BCD",
                    "MCX",
                    "NCDEX",
                    "CRYPTO",
                ]:
                    lot_size = symbol_obj.lotsize or 1
                    if new_quantity % lot_size != 0:
                        return (
                            False,
                            {
                                "status": "error",
                                "message": f"Quantity must be in multiples of lot size {lot_size}",
                                "mode": "analyze",
                            },
                            400,
                        )
                changes["quantity"] = new_quantity
                changes["pending_quantity"] = new_quantity

            # Only accept the fields that apply to this order's price_type:
            #   MARKET -> none, LIMIT -> price, SL -> price+trigger, SL-M -> trigger
            allows_price = order.price_type in ("LIMIT", "SL")
            allows_trigger = order.price_type in ("SL", "SL-M")

            if "price" in new_data and new_data["price"]:
                if not allows_price:
                    return (
                        False,
                        {
                            "status": "error",
                            "message": f"{order.price_type} orders do not accept a price",
                            "mode": "analyze",
                        },
                        400,
                    )
                changes["price"] = Decimal(str(new_data["price"]))

            if "trigger_price" in new_data and new_data["trigger_price"]:
                if not allows_trigger:
                    return (
                        False,
                        {
                            "status": "error",
                            "message": f"{order.price_type} orders do not accept a trigger_price",
                            "mode": "analyze",
                        },
                        400,
                    )
                changes["trigger_price"] = Decimal(str(new_data["trigger_price"]))

            # Only what this modify sends: a row that predates the rule can still be resized
            refusal = exchange_rule_refusal(
                order.symbol, order.exchange, changes.get("price"), changes.get("trigger_price")
            )
            if refusal:
                return False, {"status": "error", "message": refusal, "mode": "analyze"}, 400

            # Write only what actually changes, as the ORM's flush did, and only
            # while the order still rests: a fill or cancel that landed since it
            # was read wins, instead of this write quietly changing the terms of
            # an order that has already left the book.
            values = {
                name: value for name, value in changes.items() if value != getattr(order, name)
            }
            quantity = values.get("quantity", order.quantity)
            if order.action == "SELL" and order.product == "CNC" and quantity > order.quantity:
                reason = self._cnc_sell_rejection(
                    order.symbol, order.exchange, order.product, quantity, order.orderid
                )
                if reason:
                    return False, {"status": "error", "message": reason, "mode": "analyze"}, 400

            # Re-reserve margin for the new size / price, on the basis placement used: trigger
            # for SL/SL-M, else the order's price. A row with no recorded margin keeps the legacy
            # path (0.00; NULL is an explicit zero reservation). Staged: the funds move commits
            # with the order row or not at all.
            unchanged = [
                SandboxOrders.id == order.id,
                SandboxOrders.order_status.in_(_PENDING_STATUSES),
            ]
            held = order.margin_blocked
            if (held is None or held != 0) and values:
                basis = values.get(
                    "trigger_price" if allows_trigger else "price",
                    order.trigger_price if allows_trigger else order.price,
                )
                margin, message = self._margin_to_block(
                    order.symbol, order.exchange, order.action, order.product, quantity, basis, order.orderid
                )
                if margin is None:
                    return (
                        False,
                        {
                            "status": "error",
                            "message": f"Unable to calculate margin: {message}",
                            "mode": "analyze",
                        },
                        400,
                    )
                extra = margin - (held or Decimal("0"))
                if extra:
                    stage = (
                        self._check_and_stage_margin
                        if extra > 0
                        else self.fund_manager.stage_margin_delta
                    )
                    success, message = stage(extra, f"Order modified: {orderid}")
                    if not success:
                        db_session.rollback()
                        return False, {"status": "error", "message": message, "mode": "analyze"}, 400
                    # A concurrent modify that already moved the margin wins.
                    unchanged.append(SandboxOrders.margin_blocked == held)
                    values["margin_blocked"] = margin if margin > 0 else null()

            values["update_timestamp"] = datetime.now(pytz.timezone("Asia/Kolkata"))
            modified = db_session.execute(
                update(SandboxOrders)
                .where(*unchanged)
                .values(**values),
                execution_options={"synchronize_session": False},
            )
            if modified.rowcount != 1:
                db_session.rollback()
                db_session.refresh(order)
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Cannot modify order in {order.order_status} status",
                        "mode": "analyze",
                    },
                    400,
                )

            db_session.commit()

            logger.info(f"Order modified: {orderid}")

            return (
                True,
                {
                    "status": "success",
                    "orderid": orderid,
                    "message": "Order modified successfully",
                    "mode": "analyze",
                },
                200,
            )

        except Exception as e:
            db_session.rollback()
            logger.exception(f"Error modifying order {orderid}: {e}")
            return (
                False,
                {
                    "status": "error",
                    "message": f"Error modifying order: {str(e)}",
                    "mode": "analyze",
                },
                500,
            )

    def cancel_order(self, orderid):
        """
        Cancel an existing open order

        Args:
            orderid: str - Order ID to cancel

        Returns:
            tuple: (success: bool, response: dict, status_code: int)
        """
        try:
            # Get existing order
            order = SandboxOrders.query.filter_by(orderid=orderid, user_id=self.user_id).first()

            if not order:
                return (
                    False,
                    {"status": "error", "message": f"Order {orderid} not found", "mode": "analyze"},
                    404,
                )

            # Orders resting in the exchange's regular book (open) or its
            # Stop-Loss book (trigger pending) can both be cancelled on a real
            # exchange - only a terminal status (complete/cancelled/rejected)
            # blocks it.
            if order.order_status not in ("open", "trigger pending"):
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Cannot cancel order in {order.order_status} status",
                        "mode": "analyze",
                    },
                    400,
                )

            # What to release is worked out before the status changes: the
            # fallback below can fetch a quote, and the cancel itself holds the
            # database's write lock until it commits.
            release_amount = None
            release_note = None

            # New zero reservations are stored as NULL; old migrations used
            # zero as the column default, so those rows still need fallback.
            recorded_amount = getattr(order, "margin_blocked", None)
            has_recorded_margin = hasattr(order, "margin_blocked") and (
                recorded_amount is None or recorded_amount > 0
            )

            # Rows created before the NULL sentinel can still be recognized as
            # no-margin closes while their position is open. Other legacy zeros
            # use the recalculation fallback.
            if not has_recorded_margin and recorded_amount == 0:
                position = SandboxPositions.query.filter_by(
                    user_id=self.user_id,
                    symbol=order.symbol,
                    exchange=order.exchange,
                    product=order.product,
                ).first()
                has_recorded_margin = bool(
                    position
                    and position.quantity != 0
                    and order.quantity <= abs(position.quantity)
                    and (
                        (position.quantity > 0 and order.action == "SELL")
                        or (position.quantity < 0 and order.action == "BUY")
                    )
                )

            if has_recorded_margin:
                if recorded_amount and recorded_amount > 0:
                    release_amount = recorded_amount
                    release_note = (
                        f"Released margin ₹{recorded_amount} for cancelled order {orderid}"
                    )
                else:
                    release_note = f"No margin to release for cancelled order {orderid}"
            else:
                # Fallback for old orders without margin_blocked field
                # Need to recalculate margin that was blocked based on order parameters
                # Get symbol info to determine if margin was blocked for this order (from cache)
                symbol_obj = get_symbol_info(order.symbol, order.exchange)

                if symbol_obj:
                    # Determine if this order would have had margin blocked
                    should_release_margin = False

                    if order.action == "BUY":
                        should_release_margin = True
                    elif order.action == "SELL":
                        if is_option(order.symbol, order.exchange) or is_future(
                            order.symbol, order.exchange
                        ):
                            should_release_margin = True
                        elif order.product in ["MIS", "NRML"]:
                            should_release_margin = True

                    if should_release_margin:
                        # Get price for margin calculation
                        if not order.price:
                            # If price is not set (old MARKET orders), fetch current LTP
                            try:
                                from sandbox.execution_engine import ExecutionEngine

                                engine = ExecutionEngine()
                                quote = engine._fetch_quote(order.symbol, order.exchange)
                                if quote and quote.get("ltp"):
                                    order_price = Decimal(str(quote["ltp"]))
                                else:
                                    logger.error(
                                        f"Cannot fetch LTP for {order.symbol} to calculate margin release"
                                    )
                                    order_price = Decimal("0")
                            except Exception as e:
                                logger.exception(f"Error fetching quote for margin release: {e}")
                                order_price = Decimal("0")
                        else:
                            order_price = order.price

                        # Calculate margin that was blocked
                        if order_price > 0:
                            margin_blocked, _ = self.fund_manager.calculate_margin_required(
                                order.symbol,
                                order.exchange,
                                order.product,
                                order.quantity,
                                order_price,
                                order.action,
                            )
                            if margin_blocked:
                                release_amount = margin_blocked
                                release_note = f"Released calculated margin ₹{margin_blocked} for cancelled order {orderid}"
                    else:
                        release_note = f"No margin to release for cancelled order {orderid} ({order.action} {order.product})"

            # The cancel is one conditional UPDATE: it happens only if the order
            # still rests. Cancelling from a copy let two cancels (the user and
            # the square-off job, cancel-all and a single cancel) both release
            # the margin, and a cancel racing a fill release margin the new
            # position still held.
            cancelled = db_session.execute(
                update(SandboxOrders)
                .where(
                    SandboxOrders.id == order.id,
                    SandboxOrders.order_status.in_(_PENDING_STATUSES),
                )
                .values(
                    order_status="cancelled",
                    update_timestamp=datetime.now(pytz.timezone("Asia/Kolkata")),
                ),
                execution_options={"synchronize_session": False},
            )
            if cancelled.rowcount != 1:
                db_session.rollback()
                db_session.refresh(order)
                return (
                    False,
                    {
                        "status": "error",
                        "message": f"Cannot cancel order in {order.order_status} status",
                        "mode": "analyze",
                    },
                    400,
                )

            # Stage the release in the same transaction as the cancel claim.
            # release_margin() commits or rolls back on its own, so calling it
            # here could undo the claim and still let this method report 200.
            if release_amount is not None:
                released, reason = self.fund_manager.stage_release_margin(
                    release_amount, 0, f"Order cancelled: {orderid}", log=False
                )
                if not released:
                    db_session.rollback()
                    return (
                        False,
                        {
                            "status": "error",
                            "message": (
                                f"Cannot cancel order: {reason}. The order remains open; "
                                "check its status before trying again."
                            ),
                            "mode": "analyze",
                        },
                        409,
                    )

            db_session.commit()

            if release_note:
                logger.info(release_note)

            logger.info(f"Order cancelled: {orderid}")

            self._publish_order_update_event(order, order_status="cancelled")

            return (
                True,
                {
                    "status": "success",
                    "orderid": orderid,
                    "message": "Order cancelled successfully",
                    "mode": "analyze",
                },
                200,
            )

        except Exception as e:
            db_session.rollback()
            logger.exception(f"Error cancelling order {orderid}: {e}")
            return (
                False,
                {
                    "status": "error",
                    "message": f"Error cancelling order: {str(e)}",
                    "mode": "analyze",
                },
                500,
            )

    def _publish_order_update_event(self, order, order_status, rejection_reason=""):
        """Publish OrderUpdateEvent for a sandbox order transition (rejection
        at placement, cancellation) so the real-time order-update channel
        (socketio + websocket_proxy relay, see subscribers/wsproxy_subscriber.py)
        picks it up. Error-isolated — never let event-bus failures break order
        placement/cancellation.
        """
        try:
            from events import OrderUpdateEvent
            from utils.event_bus import bus

            bus.publish(
                OrderUpdateEvent(
                    mode="analyze",
                    api_type="sandbox.order_update",
                    request_data={"user_id": self.user_id} if self.user_id else {},
                    broker="sandbox",
                    orderid=order.orderid,
                    symbol=order.symbol,
                    exchange=order.exchange,
                    action=order.action,
                    quantity=int(order.quantity),
                    price=float(order.price or 0),
                    pricetype=order.price_type or "",
                    trigger_price=float(order.trigger_price or 0),
                    product=order.product,
                    order_status=order_status,
                    rejection_reason=rejection_reason,
                )
            )
        except Exception as pub_err:
            logger.debug(f"Failed to publish OrderUpdateEvent for {order.orderid}: {pub_err}")

    def get_orderbook(self):
        """Get all orders for the user for current session only"""
        try:
            import os
            from datetime import datetime

            from sandbox.session_boundary import IST, last_session_expiry_local

            # Get session expiry time from config (e.g., '03:00'); this is an IST
            # wall-clock time (broker sessions expire ~3 AM IST), not server-local.
            session_expiry_str = os.getenv("SESSION_EXPIRY_TIME", "03:00")

            # SandboxOrders.order_timestamp is always stamped explicitly at insert time
            # (see order_timestamp=datetime.now(pytz.timezone("Asia/Kolkata")) above) with
            # naive IST wall-clock time - the column's func.now() default is never actually
            # hit for this table. SQLite drops the tzinfo on write, so the stored value is
            # naive IST: resolve the session boundary in the same convention rather than
            # converting it to UTC first (that used to skew this comparison by 5.5h).
            session_start = last_session_expiry_local(session_expiry_str, datetime.now(IST))

            orders = (
                SandboxOrders.query.filter(
                    SandboxOrders.user_id == self.user_id,
                    SandboxOrders.order_timestamp >= session_start,
                )
                .order_by(SandboxOrders.order_timestamp.desc())
                .all()
            )

            orderbook = []
            for order in orders:
                orderbook.append(
                    {
                        "orderid": order.orderid,
                        "symbol": order.symbol,
                        "exchange": order.exchange,
                        "action": order.action,
                        "quantity": order.quantity,
                        "price": float(order.price) if order.price else 0.0,
                        "trigger_price": float(order.trigger_price) if order.trigger_price else 0.0,
                        "pricetype": order.price_type,  # Match broker API format
                        "product": order.product,
                        "order_status": api_order_status(order.order_status),
                        "average_price": float(order.average_price) if order.average_price else 0.0,
                        "filled_quantity": order.filled_quantity,
                        "pending_quantity": order.pending_quantity,
                        "rejection_reason": order.rejection_reason
                        or "",  # Include rejection reason
                        "timestamp": order.order_timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "strategy": order.strategy or "",
                    }
                )

            # Calculate statistics
            statistics = self._calculate_order_statistics(orders)

            return (
                True,
                {
                    "status": "success",
                    "data": {"orders": orderbook, "statistics": statistics},
                    "mode": "analyze",
                },
                200,
            )

        except Exception as e:
            logger.exception(f"Error getting orderbook: {e}")
            return (
                False,
                {
                    "status": "error",
                    "message": f"Error getting orderbook: {str(e)}",
                    "mode": "analyze",
                },
                500,
            )

    def get_order_status(self, orderid):
        """Get status of a specific order"""
        try:
            order = SandboxOrders.query.filter_by(orderid=orderid, user_id=self.user_id).first()

            if not order:
                return (
                    False,
                    {"status": "error", "message": f"Order {orderid} not found", "mode": "analyze"},
                    404,
                )

            return (
                True,
                {
                    "status": "success",
                    "data": {
                        "orderid": order.orderid,
                        "symbol": order.symbol,
                        "exchange": order.exchange,
                        "action": order.action,
                        "quantity": order.quantity,
                        "price": float(order.price) if order.price else 0.0,
                        "trigger_price": float(order.trigger_price) if order.trigger_price else 0.0,
                        "price_type": order.price_type,
                        "product": order.product,
                        "order_status": api_order_status(order.order_status),
                        "average_price": float(order.average_price) if order.average_price else 0.0,
                        "filled_quantity": order.filled_quantity,
                        "pending_quantity": order.pending_quantity,
                        "timestamp": order.order_timestamp.strftime("%Y-%m-%d %H:%M:%S"),
                        "strategy": order.strategy or "",
                    },
                    "mode": "analyze",
                },
                200,
            )

        except Exception as e:
            logger.exception(f"Error getting order status: {e}")
            return (
                False,
                {
                    "status": "error",
                    "message": f"Error getting order status: {str(e)}",
                    "mode": "analyze",
                },
                500,
            )

    def _validate_order(self, order_data):
        """Validate order parameters"""
        required_fields = ["symbol", "exchange", "action", "quantity", "price_type", "product"]

        for field in required_fields:
            if field not in order_data or not order_data[field]:
                return False, f"Missing required field: {field}"

        # Validate action
        if order_data["action"].upper() not in ["BUY", "SELL"]:
            return False, "Invalid action. Must be BUY or SELL"

        # Validate price_type
        if order_data["price_type"].upper() not in ["MARKET", "LIMIT", "SL", "SL-M"]:
            return False, "Invalid price_type. Must be MARKET, LIMIT, SL, or SL-M"

        # Validate product
        if order_data["product"].upper() not in ["CNC", "NRML", "MIS"]:
            return False, "Invalid product. Must be CNC, NRML, or MIS"

        # Validate product-exchange compatibility
        exchange = order_data["exchange"].upper()
        product = order_data["product"].upper()

        # Equity exchanges (NSE/BSE cash segment): Only CNC and MIS allowed
        if exchange in ["NSE", "BSE"]:
            if product == "NRML":
                return (
                    False,
                    f"NRML product not allowed for {exchange} equity segment. Use CNC for delivery or MIS for intraday.",
                )

        # Derivatives exchanges (F&O, Commodity, Currency): Only NRML and MIS allowed
        if exchange in ["NFO", "BFO", "MCX", "CDS", "BCD", "NCDEX", "CRYPTO"]:
            if product == "CNC":
                return (
                    False,
                    f"CNC product not allowed for {exchange} derivatives segment. Use NRML for carryforward or MIS for intraday.",
                )

        # Validate quantity
        try:
            quantity = int(order_data["quantity"])
            if quantity <= 0:
                return False, "Quantity must be positive"
        except (ValueError, TypeError):
            return False, "Invalid quantity"

        # Validate price for LIMIT and SL orders
        if order_data["price_type"].upper() in ["LIMIT", "SL"]:
            if "price" not in order_data or not order_data["price"]:
                return False, f"{order_data['price_type']} orders require price"
            try:
                price = float(order_data["price"])
                if price <= 0:
                    return False, "Price must be positive"
            except (ValueError, TypeError):
                return False, "Invalid price"

        # Validate trigger_price for SL and SL-M orders
        if order_data["price_type"].upper() in ["SL", "SL-M"]:
            if "trigger_price" not in order_data or not order_data["trigger_price"]:
                return False, f"{order_data['price_type']} orders require trigger_price"
            try:
                trigger_price = float(order_data["trigger_price"])
                if trigger_price <= 0:
                    return False, "Trigger price must be positive"
            except (ValueError, TypeError):
                return False, "Invalid trigger_price"

        refusal = exchange_rule_refusal(
            order_data["symbol"],
            exchange,
            *(
                order_data.get(field)
                for field, types in (("price", ("LIMIT", "SL")), ("trigger_price", ("SL", "SL-M")))
                if order_data["price_type"].upper() in types
            ),
        )
        if refusal:
            return False, refusal

        # Validate exchange — use the central VALID_EXCHANGES so adding a new
        # exchange (NCO, GLOBAL_INDEX, ...) is a one-place change in
        # utils/constants.py.
        if order_data["exchange"].upper() not in VALID_EXCHANGES:
            return False, f"Invalid exchange. Must be one of {', '.join(VALID_EXCHANGES)}"

        return True, "Validation passed"

    def _generate_order_id(self):
        """
        Generate unique order ID in format: YYMMDD + 8-digit sequence
        Example: 26101250400000 (Year 2026, Oct 12th, 14:00:00.000 IST)

        The sequence is the millisecond of the IST day (at most 86,399,999, so
        it fits in eight digits), raised to one past the last id this process
        issued, so two orders in the same millisecond still differ. An id
        already stored is skipped, which covers a restart and the random ids
        the previous scheme issued earlier the same day.

        The previous scheme combined the microsecond field with a random number
        from 0 to 99. The hour, minute and second never reached the id, so every
        order on a day drew from the same hundred million values, and a clash
        failed the insert after the order's margin was already blocked.
        """
        global _last_order_day, _last_order_seq

        now = datetime.now(pytz.timezone("Asia/Kolkata"))
        date_prefix = now.strftime("%y%m%d")  # YYMMDD format
        ms_of_day = (
            now.hour * 3600 + now.minute * 60 + now.second
        ) * 1000 + now.microsecond // 1000

        while True:
            with _order_id_lock:
                if _last_order_day != date_prefix:
                    _last_order_day = date_prefix
                    _last_order_seq = -1
                _last_order_seq = max(ms_of_day, _last_order_seq + 1)
                orderid = f"{date_prefix}{_last_order_seq:08d}"

            # Outside the lock: no other thread can be handed this id, and the
            # lookup is the only I/O. The orderid column is uniquely indexed.
            taken = (
                db_session.query(SandboxOrders.id).filter(SandboxOrders.orderid == orderid).first()
            )
            if taken is None:
                return orderid

    def _calculate_order_statistics(self, orders):
        """Calculate order statistics matching broker API format"""
        # Count orders by action
        total_buy_orders = sum(1 for o in orders if o.action == "BUY")
        total_sell_orders = sum(1 for o in orders if o.action == "SELL")

        # Count orders by the status the order book reports, so an SL or SL-M
        # order waiting for its trigger counts as open, as it reads in the book.
        statuses = [api_order_status(o.order_status) for o in orders]
        total_completed_orders = statuses.count("complete")
        total_open_orders = statuses.count("open")
        total_rejected_orders = statuses.count("rejected")

        return {
            "total_buy_orders": total_buy_orders,
            "total_sell_orders": total_sell_orders,
            "total_completed_orders": total_completed_orders,
            "total_open_orders": total_open_orders,
            "total_rejected_orders": total_rejected_orders,
        }
