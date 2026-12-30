"""
OpenAlgo Python Bot is running.
"""

import time
from datetime import datetime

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
    global entry_price, stoploss_price
    print(f"Waiting for order execution: {order_id}")
    for _ in range(20):
        status_resp = client.orderstatus(order_id=order_id, strategy=STRATEGY_NAME)
        data = status_resp.get("data", {})
        order_status = data.get("order_status", "").lower()

        if order_status == "complete":
            entry_price = float(data["price"])
            stoploss_price = round(entry_price - STOPLOSS_BUFFER, 1)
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
    # Never more than the account still holds (closed by hand, or squared off).
    held = held_quantity(client, STRATEGY_NAME, SYMBOL, EXCHANGE, PRODUCT)
    if held is None:
        ltp_hit = False  # retried on the next tick
        return
    if held <= 0:
        print(f"No long position in {SYMBOL} to close: nothing was sent.")
        return
    response = client.placeorder(
        strategy=STRATEGY_NAME,
        symbol=SYMBOL,
        exchange=EXCHANGE,
        action="SELL",
        price_type="MARKET",
        product=PRODUCT,
        quantity=min(QUANTITY, held),
    )
    print("Exit Order Response:", response)
    stop_if_queued(response)


def refuse_if_held():
    """/python starts a running script again after a server restart: never buy on top."""
    held = held_quantity(client, STRATEGY_NAME, SYMBOL, EXCHANGE, PRODUCT)
    if held != 0:
        message = (
            f"No entry: {SYMBOL} already shows a position, or it could not be read. "
            "No stop loss is being watched by this script: check the position yourself."
        )
        print(message)
        raise SystemExit(message)


# === Main Execution ===
if __name__ == "__main__":
    print("OpenAlgo Python Bot is running.")
    refuse_if_held()

    if place_entry_order() and wait_for_execution():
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
