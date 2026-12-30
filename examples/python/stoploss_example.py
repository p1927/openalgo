"""
OpenAlgo Python Bot is running.
"""

import json
import time
from datetime import date, datetime
from pathlib import Path

from openalgo import api

# Setup OpenAlgo client
client = api(
    api_key="your-openalgo-api-key",  # Replace with your API key
    host="http://127.0.0.1:5000",  # Replace with your API host
    ws_url="ws://127.0.0.1:8765",  # Explicit WebSocket URL (can be different from REST API host)
)

# Strategy details
STRATEGY_NAME = "LTP_Stoploss_Example"
SYMBOL = "GOLDPETAL30JUN25FUT"
EXCHANGE = "MCX"
QUANTITY = 1
PRODUCT = "MIS"
ACTION = "BUY"
PRICE_TYPE = "MARKET"
STOPLOSS_BUFFER = 5.0

order_id = None
entry_price = None
stoploss_price = None
ltp_hit = False

# The position book can trail a fill by this long: until then "flat" may only mean "not shown
# yet", and a sale already made may not be in it.
BOOK_LAG_SECONDS = 60
RETRY_SECONDS = 5  # after a refused exit
# What this script bought, kept for a restart by /python.
STATE_FILE = Path(__file__).with_suffix(".state.json")
trade = {}


def save_state():
    if "entry_price" in trade:
        STATE_FILE.write_text(json.dumps(trade))


def forget_state():
    trade.clear()
    STATE_FILE.unlink(missing_ok=True)


def remember_entry(price):
    trade.clear()
    trade.update(
        contract=[SYMBOL, EXCHANGE, PRODUCT],
        day=date.today().isoformat(),
        entry_price=price,
        filled_at=time.time(),
        sold=0,
    )
    set_levels(price)
    save_state()


def saved_entry():
    """The entry an earlier run of this script left to be watched, or None."""
    try:
        state = json.loads(STATE_FILE.read_text())
        same = state["contract"] == [SYMBOL, EXCHANGE, PRODUCT]
        # An MIS position does not outlive its day.
        if same and (PRODUCT != "MIS" or state["day"] == date.today().isoformat()):
            return state
    except (OSError, ValueError, KeyError):
        pass
    return None


def set_levels(price):
    global entry_price, stoploss_price
    entry_price = price
    stoploss_price = round(price - STOPLOSS_BUFFER, 1)


def stop_if_queued(response):
    """An order queued for approval (Semi-Auto) is NOT placed, and one with no clear answer
    may be: stop here either way, so nothing is built on it or sent twice."""
    code = response.get("code") or 0
    if response.get("status") != "success" and (
        response.get("outcome_unknown")
        or code >= 500
        or response.get("error_type") in ("timeout_error", "json_error", "unknown_error")
        or (response.get("error_type") == "http_error" and not code)
    ):
        message = (
            "No clear answer: the order may have been sent. Check the order book and positions."
        )
        print(message)
        raise SystemExit(message)
    if response.get("mode") != "semi_auto":
        return response
    message = (
        f"Order #{response.get('pending_order_id')} waits for approval in the Action Center. "
        "It is not placed; this script stops. Watch and close what you approve yourself."
    )
    print(message)
    raise SystemExit(message)


def held_quantity(client, strategy, symbol, exchange, product):
    """The account's signed position, or None when it cannot be read."""
    try:
        reply = client.openposition(
            strategy=strategy, symbol=symbol, exchange=exchange, product=product
        )
        if reply.get("status") == "success":
            return int(float(reply["quantity"]))
        print(f"[ERROR] Position not read: {reply.get('message')}")
    except Exception as e:
        print(f"[ERROR] Position not read: {e}")
    return None


# Step 1: Place a buy order
def place_entry_order():
    global order_id
    print(f"Placing {ACTION} order for {SYMBOL}...")
    response = client.placeorder(
        strategy=STRATEGY_NAME,
        symbol=SYMBOL,
        exchange=EXCHANGE,
        action=ACTION,
        price_type=PRICE_TYPE,
        product=PRODUCT,
        quantity=QUANTITY,
    )
    print("Place Order Response:", response)
    stop_if_queued(response)
    if response.get("status") == "success":
        order_id = response.get("orderid")
        return True
    return False


# Step 2: Get order status and price
def wait_for_execution():
    print(f"Waiting for order execution: {order_id}")
    for _ in range(20):
        status_resp = client.orderstatus(order_id=order_id, strategy=STRATEGY_NAME)
        data = status_resp.get("data", {})
        order_status = data.get("order_status", "").lower()

        if order_status == "complete":
            remember_entry(float(data["price"]))
            print("Order completed!")
            print(f"Entry Price : {entry_price}")
            print(f"Stoploss    : {stoploss_price}")
            return True
        elif order_status == "rejected":
            print("Order was rejected. Exiting.")
            exit(1)
        time.sleep(1)

    print("Order not completed in time. Exiting.")
    exit(1)


# Step 3: LTP Callback
def on_data_received(data):
    global ltp_hit
    if data.get("type") == "market_data" and data.get("symbol") == SYMBOL:
        ltp = float(data["data"]["ltp"])
        timestamp = data["data"]["timestamp"]
        print(f"LTP {EXCHANGE}:{SYMBOL}: {ltp} | Time: {timestamp}")
        if not ltp_hit and ltp <= stoploss_price:
            ltp_hit = True
            print(f"Stoploss hit at LTP {ltp}. Sending exit order...")
            send_exit_order()


# Step 4: Exit order logic
def send_exit_order():
    global ltp_hit
    if time.time() < trade.get("not_before", 0):
        ltp_hit = False  # retried on a later tick
        return
    # Never more than the account still holds (closed by hand, or squared off), and never
    # more in all than this script bought.
    held = held_quantity(client, STRATEGY_NAME, SYMBOL, EXCHANGE, PRODUCT)
    if held is None:
        ltp_hit = False  # retried on the next tick
        return
    quantity = min(QUANTITY - trade.get("sold", 0), max(held, 0))
    if not quantity:
        if time.time() - trade.get("filled_at", 0) < BOOK_LAG_SECONDS:
            print(f"The position book does not show the {SYMBOL} fill yet: still watching.")
            ltp_hit = False
            return
        print(f"No long position in {SYMBOL} to close: nothing was sent.")
        forget_state()
        return
    trade["exit_unanswered"] = True  # stays if no clear answer comes: never sent twice
    save_state()
    response = client.placeorder(
        strategy=STRATEGY_NAME,
        symbol=SYMBOL,
        exchange=EXCHANGE,
        action="SELL",
        price_type="MARKET",
        product=PRODUCT,
        quantity=quantity,
    )
    print("Exit Order Response:", response)
    stop_if_queued(response)
    del trade["exit_unanswered"]
    if response.get("status") != "success":  # refused, so not sent
        trade["not_before"] = time.time() + RETRY_SECONDS
        save_state()
        ltp_hit = False
        return
    trade["sold"] = trade.get("sold", 0) + quantity
    if trade["sold"] >= QUANTITY:
        forget_state()
        return
    # The rest of the entry is not in the book yet: watch on, after this sale has had time to be.
    trade["not_before"] = time.time() + BOOK_LAG_SECONDS
    save_state()
    ltp_hit = False


def refuse_if_held():
    """/python starts a running script again after a server restart: never buy on top.

    True when the position is this script's own and its stop is to be watched again. Every exit
    reads the book first, so watching sends nothing on a position that cannot be read.
    """
    held = held_quantity(client, STRATEGY_NAME, SYMBOL, EXCHANGE, PRODUCT)
    state = saved_entry()
    if state:
        fresh = time.time() - state["filled_at"] < BOOK_LAG_SECONDS
        if held is None or held > 0 or (held == 0 and fresh):
            if state.get("exit_unanswered"):
                message = (
                    "No entry: an exit was sent with no clear answer before the restart. Check "
                    "the order book and positions, and manage them yourself."
                )
                print(message)
                raise SystemExit(message)
            trade.update(state)
            set_levels(state["entry_price"])
            print(f"Watching the {SYMBOL} position bought before the restart. No new entry.")
            return True
    if held != 0:
        message = (
            f"No entry: {SYMBOL} already shows a position, or it could not be read. "
            "No stop loss is being watched by this script: check the position yourself."
        )
        print(message)
        raise SystemExit(message)
    forget_state()
    return False


# === Main Execution ===
if __name__ == "__main__":
    print("OpenAlgo Python Bot is running.")
    if refuse_if_held() or (place_entry_order() and wait_for_execution()):
        try:
            client.connect()
            client.subscribe_ltp([{"exchange": EXCHANGE, "symbol": SYMBOL}], on_data_received)

            print("Monitoring LTP for stoploss...")
            while not ltp_hit:
                time.sleep(1)

        except KeyboardInterrupt:
            print("CTRL+C received. Shutting down gracefully...")

        finally:
            client.unsubscribe_ltp([{"exchange": EXCHANGE, "symbol": SYMBOL}])
            client.disconnect()
            print("Disconnected from WebSocket.")
