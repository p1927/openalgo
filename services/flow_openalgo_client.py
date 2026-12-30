# services/flow_openalgo_client.py
"""
OpenAlgo Client Wrapper for Flow
Provides SDK-like interface using internal OpenAlgo services
"""

import functools
import inspect
import logging
from typing import Any

from database.settings_db import analyze_mode_pinned, mode_change_refusal, read_analyze_mode
from utils.broker_session_refused import explain_apikey_refusal

logger = logging.getLogger(__name__)


def _in_the_runs_mode(send):
    """Refuse an order write once the Sandbox/Live switch has moved since the run started."""

    @functools.wraps(send)
    def checked(self, *args, **kwargs):
        refused = mode_change_refusal(self.analyze)
        if refused:
            return {"status": "error", "error": refused, "code": 409}
        with analyze_mode_pinned(self.analyze):
            return send(self, *args, **kwargs)

    return checked


def _may_be_sent(result: dict[str, Any]) -> bool:
    """Whether an order send's answer leaves an order at the broker, or possibly there."""
    from services.basket_order_service import leg_accepted, refused_by
    from utils.freeze_slices import partly_sent

    if partly_sent(result):  # a paper exit part-placed answers with the refused slice's 4xx
        return True
    rows = [row for leg in result.get("results") or [] for row in leg.get("split_results") or [leg]]
    if rows:
        return any(leg_accepted(row) or row.get("outcome_unknown") for row in rows)
    return result.get("status") == "success" or not refused_by(result.get("code"))


def _order_ids(result: dict[str, Any]) -> set[str]:
    """Every order id a send's answer names (single, split, basket and sliced shapes)."""
    ids = [result.get("orderid"), *(result.get("orderids") or [])]
    for leg in result.get("results") or []:
        ids += [leg.get("orderid"), *(leg.get("orderids") or [])]
        ids += [row.get("orderid") for row in leg.get("split_results") or []]
    return {str(i) for i in ids if i}


def _notes_a_send(send):
    """Set ``sent_orders`` once an order of this run is, or may be, at the broker.

    Fork (Trade): ``before_first_send`` is called once, before the first order leaves (a one-shot
    trigger is spent there), and ``placed_orderids`` keeps the ids this run was given."""

    signature = inspect.signature(send)

    @functools.wraps(send)
    def noted(self, *args, **kwargs):
        if self.before_first_send:
            callback, self.before_first_send = self.before_first_send, None
            callback()
        # Fork (Trade D851): what was asked, for the legs queued behind it
        asked = dict(signature.bind(self, *args, **kwargs).arguments)
        del asked["self"]
        self.last_send = (send.__name__, asked)
        try:
            result = send(self, *args, **kwargs)
        except Exception:
            self.sent_orders = True
            raise
        self.sent_orders = self.sent_orders or _may_be_sent(result)
        self._note_own_orders(result)
        self.placed_orderids |= _order_ids(result)
        return result

    return noted


class FlowOpenAlgoClient:
    """
    Client wrapper that provides SDK-like interface to OpenAlgo services.
    Used by Flow workflow executor to interact with trading functionality.
    """

    def __init__(self, api_key: str):
        """
        Initialize the client with an API key.

        Args:
            api_key: The OpenAlgo API key for authentication
        """
        self.api_key = api_key
        # Fork (Trade D710): the venue this run started in. A Delay or Wait Until node can
        # outlast a Sandbox/Live switch, and nothing of the run goes to the other venue.
        self.analyze = read_analyze_mode()
        # Fork (Trade D781): a resent webhook alert must not repeat what this run sent.
        self.sent_orders = False
        # Fork (Trade): set by the executor, so the order-update trigger can leave out
        # the fills of this workflow's own orders.
        self.workflow_id: int | None = None
        self.before_first_send = None
        self.placed_orderids: set[str] = set()

    def _note_own_orders(self, result: dict[str, Any]) -> None:
        if self.workflow_id is None:
            return
        from services.flow_order_update_monitor_service import get_flow_order_update_monitor

        get_flow_order_update_monitor().note_sent(self.workflow_id, result)

    def _handle_response(
        self, success: bool, response: dict[str, Any], status_code: int
    ) -> dict[str, Any]:
        """
        Convert service response to SDK-like format.

        Args:
            success: Whether the operation succeeded
            response: Response data from the service
            status_code: HTTP status code

        Returns:
            Dictionary with 'status' and relevant data
        """
        if success:
            # Return all response fields, ensuring status is set
            result = {"status": "success"}
            for key, value in response.items():
                if key != "status":
                    result[key] = value
            return result
        else:
            return {
                "status": "error",
                "error": explain_apikey_refusal(
                    response.get("message", "Unknown error"), self.api_key
                ),
                "code": status_code,
                **{k: response[k] for k in ("closed_quantity",) if k in response},
            }

    def _handle_legs_response(
        self, success: bool, response: dict[str, Any], status_code: int
    ) -> dict[str, Any]:
        """_handle_response for a send of several orders.

        Fork (Trade): the service answers a top-level success even when a leg was refused,
        held back or unanswered, and the run would go on to its next order node. It is a
        success only when the broker accepted every order (split slices included).
        """
        from utils.order_outcome import leg_accepted, shortfall

        result = self._handle_response(success, response, status_code)
        if result["status"] != "success":
            return result
        rows = []
        for leg in result.get("results") or []:
            name = {key: leg[key] for key in ("symbol", "leg") if key in leg}
            rows += [{**name, **row} for row in leg.get("split_results") or []] or [leg]
        failed = [row for row in rows if not leg_accepted(row)]
        if not failed:
            return result

        def what(row: dict[str, Any]) -> str:
            name = row.get("symbol") or response.get("symbol") or f"leg {row.get('leg', '?')}"
            size = f" x{row['quantity']}" if row.get("quantity") else ""
            return f"{name}{size} {shortfall(row)}"

        result["status"] = "error"
        result["message"] = (
            f"{len(rows) - len(failed)} of {len(rows)} orders accepted. Check the order book. "
            + "; ".join(what(row) for row in failed)
        )
        return result

    # --- Order Operations ---

    @_notes_a_send
    @_in_the_runs_mode
    def place_order(
        self,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        price_type: str = "MARKET",
        product_type: str = "MIS",
        price: float = 0,
        trigger_price: float = 0,
        disclosed_quantity: int = 0,
        strategy: str = "flow_workflow",
    ) -> dict[str, Any]:
        """Place a regular order"""
        from services.place_order_service import place_order

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "symbol": symbol,
            "exchange": exchange,
            "action": action.upper(),
            "quantity": quantity,
            "pricetype": price_type,  # Schema expects 'pricetype' (no underscore)
            "product": product_type,  # Schema expects 'product' not 'product_type'
            "price": price,
            "trigger_price": trigger_price,
            "disclosed_quantity": disclosed_quantity,
        }

        success, response, status_code = place_order(order_data, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_notes_a_send
    @_in_the_runs_mode
    def place_smart_order(
        self,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        position_size: int = 0,
        price_type: str = "MARKET",
        product_type: str = "MIS",
        price: float = 0,
        trigger_price: float = 0,
        strategy: str = "flow_workflow",
    ) -> dict[str, Any]:
        """Place a smart order with position management"""
        from services.place_smart_order_service import place_smart_order

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "symbol": symbol,
            "exchange": exchange,
            "action": action.upper(),
            "quantity": quantity,
            "position_size": position_size,
            "pricetype": price_type,  # Schema expects 'pricetype' (no underscore)
            "product": product_type,  # Schema expects 'product' not 'product_type'
            "price": price,
            "trigger_price": trigger_price,
        }

        success, response, status_code = place_smart_order(order_data, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_in_the_runs_mode
    def modify_order(
        self,
        order_id: str,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        price_type: str = "MARKET",
        product_type: str = "MIS",
        price: float = 0,
        trigger_price: float = 0,
        disclosed_quantity: int = 0,
        strategy: str = "flow_workflow",
    ) -> dict[str, Any]:
        """Modify an existing order"""
        from services.modify_order_service import modify_order

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "orderid": order_id,
            "symbol": symbol,
            "exchange": exchange,
            "action": action.upper(),
            "quantity": quantity,
            "pricetype": price_type,  # Schema expects 'pricetype' (no underscore)
            "product": product_type,  # Schema expects 'product' not 'product_type'
            "price": price,
            "trigger_price": trigger_price,
            "disclosed_quantity": disclosed_quantity,
        }

        success, response, status_code = modify_order(order_data, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_in_the_runs_mode
    def cancel_order(self, order_id: str, strategy: str = "flow_workflow") -> dict[str, Any]:
        """Cancel an order by order ID"""
        from services.cancel_order_service import cancel_order

        # cancel_order service expects orderid as first param (string), not a dict
        success, response, status_code = cancel_order(order_id, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_in_the_runs_mode
    def cancel_all_orders(self) -> dict[str, Any]:
        """Cancel all open orders"""
        from services.cancel_all_order_service import cancel_all_orders

        success, response, status_code = cancel_all_orders(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_in_the_runs_mode
    def close_all_positions(self) -> dict[str, Any]:
        """Close all open positions (square off all)"""
        from services.close_position_service import close_position

        # close_position service closes ALL positions when called with just api_key
        success, response, status_code = close_position(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    @_in_the_runs_mode
    def close_position(
        self, symbol: str, exchange: str, product_type: str = "MIS", strategy: str = "flow_workflow"
    ) -> dict[str, Any]:
        """Close a position"""
        from services.close_position_service import close_position

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "symbol": symbol,
            "exchange": exchange,
            "product": product_type,  # Service expects 'product' not 'product_type'
        }

        success, response, status_code = close_position(order_data, api_key=self.api_key)
        result = self._handle_response(success, response, status_code)
        self._note_own_orders(result)
        return result

    @_notes_a_send
    @_in_the_runs_mode
    def basket_order(
        self, orders: list[dict[str, Any]], strategy: str = "flow_workflow"
    ) -> dict[str, Any]:
        """
        Place basket of orders.

        Args:
            orders: List of order dicts with symbol, exchange, action, quantity, etc.
            strategy: Strategy name for tracking
            trigger_price: Trigger price for SL / SL-M orders (declared last so
                existing positional callers keep working)
        """
        from services.basket_order_service import place_basket_order

        basket_data = {"strategy": strategy, "orders": orders}

        success, response, status_code = place_basket_order(basket_data, api_key=self.api_key)
        return self._handle_legs_response(success, response, status_code)

    @_notes_a_send
    @_in_the_runs_mode
    def split_order(
        self,
        symbol: str,
        exchange: str,
        action: str,
        quantity: int,
        split_size: int,
        price_type: str = "MARKET",
        product_type: str = "MIS",
        price: float = 0,
        trigger_price: float = 0,
        strategy: str = "flow_workflow",
    ) -> dict[str, Any]:
        """Place a split order"""
        from services.split_order_service import split_order

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "symbol": symbol,
            "exchange": exchange,
            "action": action.upper(),
            "quantity": quantity,
            "splitsize": split_size,
            "pricetype": price_type,  # Schema expects 'pricetype' (no underscore)
            "product": product_type,  # Schema expects 'product' not 'product_type'
            "price": price,
            "trigger_price": trigger_price,
        }

        success, response, status_code = split_order(order_data, api_key=self.api_key)
        return self._handle_legs_response(success, response, status_code)

    # --- Market Data Operations ---

    def get_quotes(self, symbol: str, exchange: str) -> dict[str, Any]:
        """Get real-time quotes for a symbol"""
        from services.quotes_service import get_quotes

        success, response, status_code = get_quotes(symbol, exchange, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_depth(self, symbol: str, exchange: str) -> dict[str, Any]:
        """Get market depth for a symbol"""
        from services.depth_service import get_depth

        success, response, status_code = get_depth(symbol, exchange, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_history(
        self,
        symbol: str,
        exchange: str,
        interval: str,
        start_date: str = None,
        end_date: str = None,
        source: str = "api",
    ) -> dict[str, Any]:
        """Get historical data for a symbol.

        interval accepts any value the connected broker's `/api/v1/intervals`
        reports (not a fixed enum) - use the Intervals node to discover them.
        source="db" routes to the local Historify DuckDB store instead of the
        broker API, which additionally supports custom research intervals
        (2m, 4m, W, M, Q) the live broker feed doesn't offer.
        """
        from services.history_service import get_history

        if source == "db" and not (start_date and end_date):
            # get_history_from_db feeds these straight into datetime.strptime,
            # which raises TypeError on None and surfaces as an opaque 500.
            return {
                "status": "error",
                "code": 400,
                "error": "source='db' requires both start_date and end_date (YYYY-MM-DD)",
            }

        success, response, status_code = get_history(
            symbol=symbol,
            exchange=exchange,
            interval=interval,
            start_date=start_date,
            end_date=end_date,
            api_key=self.api_key,
            source=source,
        )
        return self._handle_response(success, response, status_code)

    # --- Account Operations ---

    def orderbook(self) -> dict[str, Any]:
        """Get order book"""
        from services.orderbook_service import get_orderbook

        success, response, status_code = get_orderbook(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def tradebook(self) -> dict[str, Any]:
        """Get trade book"""
        from services.tradebook_service import get_tradebook

        success, response, status_code = get_tradebook(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def positionbook(self) -> dict[str, Any]:
        """Get position book"""
        from services.positionbook_service import get_positionbook

        success, response, status_code = get_positionbook(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def holdings(self) -> dict[str, Any]:
        """Get holdings"""
        from services.holdings_service import get_holdings

        success, response, status_code = get_holdings(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def funds(self) -> dict[str, Any]:
        """Get account funds"""
        from services.funds_service import get_funds

        success, response, status_code = get_funds(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_open_position(
        self, symbol: str, exchange: str, product_type: str = None
    ) -> dict[str, Any]:
        """Get open position for a specific symbol.
        Returns quantity and pnl from the matching position in positionbook.
        """
        result = self.positionbook()
        if result.get("status") != "success":
            return result

        positions = result.get("data")
        # Fork (Trade): no list is an unread book, not a flat one.
        if not isinstance(positions, list):
            return {"status": "error", "message": "the position book could not be read"}

        for pos in positions:
            if pos.get("symbol") == symbol and pos.get("exchange") == exchange:
                # Check both 'product' and 'product_type' for compatibility
                pos_product = pos.get("product") or pos.get("product_type")
                if product_type and pos_product != product_type:
                    continue
                return {
                    "status": "success",
                    "quantity": pos.get("quantity"),
                    "pnl": pos.get("pnl"),
                }

        return {"status": "success", "quantity": 0, "pnl": 0}

    # --- Options Operations ---

    def optionchain(
        self, underlying: str, exchange: str, expiry_date: str = "", strike_count: int = 10
    ) -> dict[str, Any]:
        """Get option chain data"""
        from services.option_chain_service import get_option_chain

        success, response, status_code = get_option_chain(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            strike_count=strike_count,
            api_key=self.api_key,
        )
        return self._handle_response(success, response, status_code)

    def optionsymbol(
        self,
        underlying: str,
        exchange: str,
        expiry_date: str,
        offset: str = "ATM",
        option_type: str = "CE",
    ) -> dict[str, Any]:
        """Get option symbol resolved from underlying/expiry/offset"""
        from services.option_symbol_service import get_option_symbol

        success, response, status_code = get_option_symbol(
            underlying=underlying,
            exchange=exchange,
            expiry_date=expiry_date,
            strike_int=None,
            offset=offset,
            option_type=option_type,
            api_key=self.api_key,
        )
        return self._handle_response(success, response, status_code)

    # --- Options Orders ---

    @_notes_a_send
    @_in_the_runs_mode
    def options_order(
        self,
        underlying: str,
        exchange: str,
        action: str,
        quantity: int,
        expiry_date: str,
        offset: str,
        option_type: str,
        price_type: str = "MARKET",
        product: str = "NRML",
        price: float = 0,
        splitsize: int = 0,
        strategy: str = "flow_workflow",
        # Appended last so existing positional callers keep working.
        trigger_price: float = 0,
    ) -> dict[str, Any]:
        """Place an options order with ATM/ITM/OTM offset resolution

        Args:
            underlying: Underlying symbol (e.g., NIFTY, BANKNIFTY)
            exchange: Exchange for underlying (NSE_INDEX, BSE_INDEX)
            action: BUY or SELL
            quantity: Total quantity
            expiry_date: Expiry date (e.g., 27JAN26)
            offset: Strike offset (ATM, ITM1-ITM50, OTM1-OTM50)
            option_type: CE or PE
            price_type: MARKET, LIMIT, SL, SL-M
            product: NRML, MIS
            price: Price for limit orders
            splitsize: Split large orders into smaller chunks (0 = no split)
            strategy: Strategy name for tracking
        """
        from services.place_options_order_service import place_options_order

        order_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "underlying": underlying,
            "exchange": exchange,
            "action": action.upper(),
            "quantity": quantity,
            "expiry_date": expiry_date,
            "offset": offset,
            "option_type": option_type.upper(),
            "pricetype": price_type,
            "product": product,
            "price": price,
            "trigger_price": trigger_price,
            "splitsize": splitsize,
        }

        success, response, status_code = place_options_order(order_data, api_key=self.api_key)
        return self._handle_legs_response(success, response, status_code)

    @_notes_a_send
    @_in_the_runs_mode
    def options_multi_order(
        self,
        underlying: str,
        exchange: str,
        expiry_date: str,
        legs: list[dict[str, Any]],
        strategy: str = "flow_workflow",
        strike_int: int = None,
    ) -> dict[str, Any]:
        """
        Place multiple option legs with common underlying.
        BUY legs are executed first for margin efficiency.

        Args:
            underlying: Underlying symbol (e.g., NIFTY, BANKNIFTY)
            exchange: Exchange for underlying (NSE_INDEX, BSE_INDEX)
            expiry_date: Expiry date (e.g., 27JAN26)
            legs: List of leg dicts with offset, option_type, action, quantity, etc.
            strategy: Strategy name for tracking
            strike_int: Optional specific strike price (overrides offset)
        """
        from services.options_multiorder_service import place_options_multiorder

        multiorder_data = {
            "apikey": self.api_key,
            "strategy": strategy,
            "underlying": underlying,
            "exchange": exchange,
            "expiry_date": expiry_date,
            "strike_int": strike_int,
            "legs": legs,
        }

        success, response, status_code = place_options_multiorder(
            multiorder_data, api_key=self.api_key
        )
        return self._handle_legs_response(success, response, status_code)

    # --- Market Calendar ---

    def holidays(self, year: int | None = None) -> dict[str, Any]:
        """Get market holidays for a year (defaults to the current year)."""
        from services.market_calendar_service import get_holidays

        success, response, status_code = get_holidays(year=year)
        return self._handle_response(success, response, status_code)

    def timings(self, date_str: str) -> dict[str, Any]:
        """Get market timings for a date (YYYY-MM-DD)."""
        from services.market_calendar_service import get_timings

        success, response, status_code = get_timings(date_str)
        return self._handle_response(success, response, status_code)

    # --- Margin ---

    def margin(
        self,
        symbol: str = "",
        exchange: str = "NSE",
        quantity: int = 0,
        price: float = 0,
        product_type: str = "MIS",
        action: str = "BUY",
        price_type: str = "MARKET",
        positions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Margin required for one position, or for a basket.

        The service calculates a basket, so a single position is sent as a
        one-element array. `positions` takes precedence when supplied.
        """
        from services.margin_service import calculate_margin

        if not positions:
            positions = [
                {
                    "exchange": exchange,
                    "symbol": symbol,
                    "action": action.upper(),
                    "quantity": str(quantity),
                    "product": product_type,
                    "pricetype": price_type,
                    "price": str(price),
                }
            ]

        margin_data = {"apikey": self.api_key, "positions": positions}
        success, response, status_code = calculate_margin(margin_data, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    # --- Alerts ---

    def whatsapp(self, message: str, to: str | None = None) -> dict[str, Any]:
        """Send a WhatsApp text message via the paired bot device.

        `to` is E.164-style digits (e.g. "919876543210"); empty/None sends
        to the paired device's own number (self). Mirrors `telegram()`'s
        shape but calls WhatsAppBotService directly since /api/v1/whatsapp
        has no single service-layer facade function (see
        docs/prompt/services_documentation.md — whatsapp is REST-only).
        """
        from services.whatsapp_bot_service import (
            normalize_phone,
            phone_to_jid,
            whatsapp_bot_service,
        )

        try:
            if not whatsapp_bot_service.is_ready():
                return {
                    "status": "error",
                    "error": whatsapp_bot_service.unavailable_reason()
                    or "WhatsApp is not paired or not connected. Pair the device from /whatsapp.",
                }

            target = None
            if to:
                digits = normalize_phone(to)
                if not digits:
                    return {"status": "error", "error": f"Invalid WhatsApp phone number: {to}"}
                target = [phone_to_jid(digits)]

            report = whatsapp_bot_service.send_sync(to=target, text=message)
            if report.get("failed"):
                return {
                    "status": "error",
                    "error": report["failed"][0].get("error", "send failed"),
                    "data": report,
                }
            return {"status": "success", "data": report}

        except Exception as e:
            logger.exception(f"Error sending WhatsApp alert: {e}")
            return {"status": "error", "error": str(e)}

    def telegram(self, message: str) -> dict[str, Any]:
        """Send a Telegram alert using existing telegram_alert_service"""
        from datetime import datetime

        from database.telegram_db import get_telegram_user_by_username
        from services.telegram_alert_service import alert_executor, telegram_alert_service

        try:
            # Respect the Telegram bot's on/off state. A running Flow strategy
            # must not keep emitting alerts after the bot has been stopped
            # (GitHub issue #1577).
            if not telegram_alert_service.is_bot_active():
                logger.info("Telegram bot is stopped; skipping Flow alert")
                return {"status": "error", "error": "Telegram bot is stopped"}

            # Get username from API key
            from database.auth_db import verify_api_key

            username = verify_api_key(self.api_key)
            if not username:
                return {"status": "error", "error": "Invalid API key"}

            # Get telegram user by username
            telegram_user = get_telegram_user_by_username(username)
            if not telegram_user:
                logger.info(f"No telegram user linked for username: {username}")
                return {
                    "status": "error",
                    "error": f"No Telegram account linked for user: {username}",
                }

            if not telegram_user.get("notifications_enabled"):
                logger.info(f"Notifications disabled for telegram user: {username}")
                return {"status": "error", "error": "Telegram notifications are disabled"}

            telegram_id = telegram_user["telegram_id"]

            # Format the message with timestamp
            timestamp = datetime.now().strftime("%H:%M:%S")
            formatted_message = (
                f"*Flow Alert*\n─────────────────────\n{message}\n\nTime: {timestamp}"
            )

            # Submit to the shared telegram_alert_service thread pool (non-blocking).
            # Reuses the module-level executor instead of creating a per-call pool.
            alert_executor.submit(
                telegram_alert_service.send_alert_sync, telegram_id, formatted_message
            )

            return {"status": "success", "data": {"message": "Alert queued successfully"}}

        except Exception as e:
            logger.exception(f"Error sending Telegram alert: {e}")
            return {"status": "error", "error": str(e)}

    def slack(self, message: str) -> dict[str, Any]:
        """Post a message to the Slack webhook saved on the /slack page."""
        return self._webhook_alert("slack", message)

    def discord(self, message: str) -> dict[str, Any]:
        """Post a message to the Discord webhook saved on the /discord page."""
        return self._webhook_alert("discord", message)

    def _webhook_alert(self, channel_name: str, message: str) -> dict[str, Any]:
        """Queue ``message`` on a webhook channel, under the notify API's rules.

        Same rules as ``POST /api/v1/<channel>/notify``: the channel must be
        switched on at /alerts with a webhook saved. Queued rather than
        awaited, like the Telegram node, so a slow provider never holds the
        workflow. A message over the channel's limit is shortened, not
        refused: nobody is watching a running workflow to send it again.
        """
        from services.alerts.notify import notify
        from services.alerts.registry import get_webhook_channel

        channel = get_webhook_channel(channel_name)
        try:
            result = notify(channel, message, shorten=True)
        except Exception:
            logger.exception(f"Could not send a {channel.label} alert from Flow")
            return {
                "status": "error",
                "error": f"The {channel.label} alert could not be sent. The OpenAlgo log has the details.",
            }
        if result.ok:
            return {"status": "success", "data": {"message": result.message}}
        return {"status": "error", "error": result.message}

    # --- Additional Data Services ---

    def get_multi_quotes(self, symbols: list[dict[str, str]]) -> dict[str, Any]:
        """Get quotes for multiple symbols"""
        from services.quotes_service import get_multiquotes

        success, response, status_code = get_multiquotes(symbols, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_order_status(self, order_id: str) -> dict[str, Any]:
        """Get status of a specific order"""
        from services.orderstatus_service import get_order_status

        status_data = {"orderid": order_id}
        success, response, status_code = get_order_status(status_data, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def symbol(self, symbol: str, exchange: str) -> dict[str, Any]:
        """Get symbol info (lotsize, tick_size, expiry, etc.)"""
        from services.symbol_service import get_symbol_info

        success, response, status_code = get_symbol_info(symbol, exchange, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_intervals(self) -> dict[str, Any]:
        """Get supported intervals for the broker"""
        from services.intervals_service import get_intervals

        success, response, status_code = get_intervals(api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def search_symbols(self, query: str, exchange: str = None) -> dict[str, Any]:
        """Search for symbols"""
        from services.search_service import search_symbols

        success, response, status_code = search_symbols(query, exchange, api_key=self.api_key)
        return self._handle_response(success, response, status_code)

    def get_expiry(
        self, symbol: str, exchange: str, instrumenttype: str = "options"
    ) -> dict[str, Any]:
        """Get expiry dates for F&O symbols"""
        from services.expiry_service import get_expiry_dates

        success, response, status_code = get_expiry_dates(
            symbol, exchange, instrumenttype, api_key=self.api_key
        )
        return self._handle_response(success, response, status_code)

    def syntheticfuture(self, underlying: str, exchange: str, expiry_date: str) -> dict[str, Any]:
        """Calculate synthetic future price using ATM options"""
        from services.synthetic_future_service import calculate_synthetic_future

        success, response, status_code = calculate_synthetic_future(
            underlying=underlying, exchange=exchange, expiry_date=expiry_date, api_key=self.api_key
        )
        return self._handle_response(success, response, status_code)

    def get_option_greeks(
        self,
        symbol: str,
        exchange: str,
        underlying_symbol: str = None,
        underlying_exchange: str = None,
        interest_rate: float = 0.0,
    ) -> dict[str, Any]:
        """Get option greeks (Delta, Gamma, Theta, Vega, Rho) and IV"""
        from services.option_greeks_service import get_option_greeks

        success, response, status_code = get_option_greeks(
            option_symbol=symbol,
            exchange=exchange,
            interest_rate=interest_rate,
            underlying_symbol=underlying_symbol,
            underlying_exchange=underlying_exchange,
            api_key=self.api_key,
        )
        return self._handle_response(success, response, status_code)


def get_flow_client(api_key: str) -> FlowOpenAlgoClient:
    """
    Factory function to create a Flow OpenAlgo client.

    Args:
        api_key: The OpenAlgo API key

    Returns:
        FlowOpenAlgoClient instance
    """
    return FlowOpenAlgoClient(api_key)
