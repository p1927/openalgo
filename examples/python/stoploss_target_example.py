"""
CRUDEOIL Buy Order with Websocket-Based SL/Target Monitoring
Stop Loss: 10 points | Target: 10 points
"""

import json
import time
from datetime import date
from pathlib import Path

from openalgo import api

# Configuration
API_KEY = "your-api-key-here"
HOST = "http://127.0.0.1:5000"
WS_URL = "ws://127.0.0.1:8765"

SYMBOL = "CRUDEOIL16JAN26FUT"
EXCHANGE = "MCX"
QUANTITY = 100
PRODUCT = "NRML"
STRATEGY = "SL_Target_Bot"

STOP_LOSS_POINTS = 3
TARGET_POINTS = 3

# Global variables
entry_price = 0
stop_loss = 0
target = 0
position_active = False
client = None

# The position book can trail a fill by this long: until then "flat" may only mean "not shown
# yet", and a sale already made may not be in it.
BOOK_LAG_SECONDS = 60
RETRY_SECONDS = 5  # after a refused exit
FILL_WAIT_SECONDS = 30  # then the current price stands in for an unread fill price
WARN_EVERY_SECONDS = 60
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


def remember_order(order_id):
    """Saved as soon as the entry is accepted, so a restart while its fill is unread does not buy again."""
    trade.clear()
    trade.update(
        contract=[SYMBOL, EXCHANGE, PRODUCT],
        day=date.today().isoformat(),
        order_id=order_id,
        filled_at=time.time(),
        sold=0,
    )
    STATE_FILE.write_text(json.dumps(trade))


def read_order(order_id):
    """(order status, average fill price); ("", 0) for what cannot be read."""
    try:
        data = client.orderstatus(order_id=order_id, strategy=STRATEGY).get("data") or {}
        status = str(data.get("order_status") or "").lower()
        return status, float(data.get("average_price") or 0)
    except Exception as e:
        print(f"[ERROR] Order status not read: {e}")
        return "", 0.0


def last_price():
    try:
        return float(client.quotes(symbol=SYMBOL, exchange=EXCHANGE)["data"]["ltp"])
    except Exception as e:
        print(f"[ERROR] Price not read: {e}")
        return 0.0


def wait_for_fill():
    """The price to set the stop from, or None when the order is over and nothing is held.

    Never gives up while a position may exist: a script that exits here leaves it with no stop.
    """
    order_id = trade.get("order_id")
    warn_at = 0
    while True:
        status, price = read_order(order_id)
        if status == "complete" and price > 0:
            return price
        held = held_quantity(client, STRATEGY, SYMBOL, EXCHANGE, PRODUCT)
        has_position = held is not None and held > 0
        waited = time.time() - trade["filled_at"]
        over = status == "rejected" or (
            status in ("cancelled", "complete") and held == 0 and waited > BOOK_LAG_SECONDS
        )
        if over and not has_position:
            print(f"Order {order_id} is {status} and no {SYMBOL} is held: nothing to protect.")
            forget_state()
            return None
        # ponytail: the current price stands in for the unread fill price, and is not corrected
        # later. A filled order or a held position is needed first.
        if waited >= FILL_WAIT_SECONDS and (status == "complete" or has_position):
            price = last_price()
            if price > 0:
                print(
                    f"WARNING: the fill price of order {order_id} is not read. The stop is set "
                    f"from the current price {price}, NOT from what you paid: check it."
                )
                return price
        if time.time() >= warn_at:
            warn_at = time.time() + WARN_EVERY_SECONDS
            print(
                f"WARNING: {SYMBOL} has NO stop yet: order {order_id} fill not read (status "
                f"{status or 'unreadable'}). Still asking. Check the order book and positions."
            )
        time.sleep(1)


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
    global entry_price, stop_loss, target
    entry_price = price
    stop_loss = price - STOP_LOSS_POINTS
    target = price + TARGET_POINTS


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


def place_entry_order():
    """Place market buy order"""
    response = client.placeorder(
        strategy=STRATEGY,
        symbol=SYMBOL,
        action="BUY",
        exchange=EXCHANGE,
        price_type="MARKET",
        product=PRODUCT,
        quantity=QUANTITY,
    )
    print(f"Entry Order Response: {response}")
    stop_if_queued(response)
    return response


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


def exit_position(reason):
    """Exit the position"""
    global position_active
    if time.time() < trade.get("not_before", 0):
        return None
    print(f"\n>>> EXIT TRIGGERED: {reason}")
    # Never more than the account still holds (closed by hand, or squared off), and never
    # more in all than this script bought.
    held = held_quantity(client, STRATEGY, SYMBOL, EXCHANGE, PRODUCT)
    if held is None:
        return None  # still active: retried on the next tick
    quantity = min(QUANTITY - trade.get("sold", 0), max(held, 0))
    if not quantity:
        if time.time() - trade.get("filled_at", 0) < BOOK_LAG_SECONDS:
            print(f"The position book does not show the {SYMBOL} fill yet: still watching.")
            return None
        print(f"No long position in {SYMBOL} to close: nothing was sent.")
        forget_state()
        position_active = False
        return None
    trade["exit_unanswered"] = True  # stays if no clear answer comes: never sent twice
    save_state()
    response = client.placeorder(
        strategy=STRATEGY,
        symbol=SYMBOL,
        action="SELL",
        exchange=EXCHANGE,
        price_type="MARKET",
        product=PRODUCT,
        quantity=quantity,
    )
    print(f"Exit Order Response: {response}")
    stop_if_queued(response)
    del trade["exit_unanswered"]
    if response.get("status") != "success":  # refused, so not sent
        trade["not_before"] = time.time() + RETRY_SECONDS
        save_state()
        return response
    trade["sold"] = trade.get("sold", 0) + quantity
    if trade["sold"] >= QUANTITY:
        forget_state()
        position_active = False
    else:
        # The rest of the entry is not in the book yet: watch on, after this sale has had time
        # to be.
        trade["not_before"] = time.time() + BOOK_LAG_SECONDS
        save_state()
    return response


def on_ltp_update(data):
    """Callback for LTP updates - check SL/Target"""
    global position_active, stop_loss, target, entry_price

    if not position_active:
        return

    try:
        ltp = float(data["data"]["ltp"])

        print(
            f"LTP: {ltp:.2f} | Entry: {entry_price:.2f} | SL: {stop_loss:.2f} | Target: {target:.2f}",
            end="\r",
        )

        # Check stop loss
        if ltp <= stop_loss:
            exit_position(f"STOP LOSS HIT at {ltp:.2f}")

        # Check target
        elif ltp >= target:
            exit_position(f"TARGET HIT at {ltp:.2f}")

    except Exception as e:
        print(f"Error processing update: {e}")


def refuse_if_held():
    """/python starts a running script again after a server restart: never buy on top.

    True when the position is this script's own and its stop is to be watched again. Every exit
    reads the book first, so watching sends nothing on a position that cannot be read.
    """
    held = held_quantity(client, STRATEGY, SYMBOL, EXCHANGE, PRODUCT)
    state = saved_entry()
    if state:
        fresh = time.time() - state["filled_at"] < BOOK_LAG_SECONDS
        pending = "entry_price" not in state  # accepted, fill price not read yet
        # An order of an earlier day is no longer in the order book.
        today = state["day"] == date.today().isoformat()
        waiting = pending and today and (held is None or held >= 0)
        if waiting or (not pending and (held is None or held > 0 or (held == 0 and fresh))):
            if state.get("exit_unanswered"):
                message = (
                    "No entry: an exit was sent with no clear answer before the restart. Check "
                    "the order book and positions, and manage them yourself."
                )
                print(message)
                raise SystemExit(message)
            trade.update(state)
            if not pending:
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


def main():
    global client, position_active

    # Initialize client with WebSocket
    client = api(api_key=API_KEY, host=HOST, ws_url=WS_URL, verbose=True)

    print("=" * 50)
    print("CRUDEOIL BUY - SL/Target Monitor")
    print(f"Stop Loss: {STOP_LOSS_POINTS} pts | Target: {TARGET_POINTS} pts")
    print("=" * 50)

    if not refuse_if_held():
        # Step 1: Place entry order
        print("\nPlacing BUY order...")
        entry_response = place_entry_order()

        if entry_response.get("status") != "success":
            print(f"Order failed: {entry_response}")
            return

        order_id = entry_response.get("orderid")
        print(f"Order ID: {order_id}")
        remember_order(order_id)

    if "entry_price" not in trade:
        # Step 2: Get fill price from order status
        print("\nFetching fill price from order status...")
        fill_price = wait_for_fill()
        if fill_price is None:
            return
        remember_entry(fill_price)

        print(f"\nEntry Price: {entry_price:.2f}")
        print(f"Stop Loss: {stop_loss:.2f}")
        print(f"Target: {target:.2f}")

    position_active = True

    # Step 3: Connect to WebSocket for monitoring
    print("\nConnecting to WebSocket...")
    client.connect()

    instruments = [{"exchange": EXCHANGE, "symbol": SYMBOL}]
    client.subscribe_ltp(instruments, on_data_received=on_ltp_update)

    print("Monitoring for SL/Target... Press Ctrl+C to exit\n")

    # Keep running until position exits
    try:
        while position_active:
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\n\nManual exit requested...")

    # Cleanup
    print("Cleaning up...")
    client.unsubscribe_ltp(instruments)
    client.disconnect()
    print("Done.")


if __name__ == "__main__":
    main()
