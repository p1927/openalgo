import os
import time

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from openalgo import api

print("OpenAlgo Python Bot is running.")

# =====================================
# OpenAlgo Client
# =====================================
client = api(
    api_key=os.getenv("OPENALGO_API_KEY"),
    host="http://127.0.0.1:5000",
)

NIFTY_LOT = 75
LOTS = 1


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


# =====================================
# STOPLOSS USING placeorder
# =====================================
def place_stoploss_order(symbol, sl_trigger, quantity):
    sl_price = round(sl_trigger + 2, 2)  # Trigger + 2 buffer for SL-LIMIT

    print(f"Sending SL Order → {symbol}")
    print(f"Trigger: {sl_trigger} | Price: {sl_price}")

    response = client.placeorder(
        strategy="NIFTY_09DEC25_STOPLOSS",
        symbol=symbol,
        action="BUY",  # BUY to exit short position
        exchange="NFO",
        price_type="SL",  # STOPLOSS-LIMIT order
        product="NRML",
        quantity=str(quantity),
        price=str(sl_price),
        trigger_price=str(sl_trigger),
        disclosed_quantity="0",
    )

    print("SL ORDER RESPONSE:", response)
    stop_if_queued(response)
    return response


# =====================================
# MAIN STRATEGY: ENTRY + STOPLOSS
# =====================================
def place_nifty_straddle_with_sl():
    print("\n Scheduled Trigger — Placing NIFTY Straddle...")

    # STEP 1 — Fetch NIFTY quote
    quote = client.quotes(symbol="NIFTY", exchange="NSE_INDEX")
    print("NIFTY QUOTE:", quote)

    qty = LOTS * NIFTY_LOT

    # STEP 2 — ENTRY using optionsmultiorder
    entry = client.optionsmultiorder(
        strategy="NIFTY_09DEC25_STRADDLE",
        underlying="NIFTY",
        exchange="NSE_INDEX",
        legs=[
            {
                "offset": "ATM",
                "option_type": "CE",
                "action": "SELL",
                "quantity": qty,
                "expiry_date": "30JUN26",
                "product": "NRML",
                "pricetype": "MARKET",
                "splitsize": 0,
            },
            {
                "offset": "ATM",
                "option_type": "PE",
                "action": "SELL",
                "quantity": qty,
                "expiry_date": "30JUN26",
                "product": "NRML",
                "pricetype": "MARKET",
                "splitsize": 0,
            },
        ],
    )

    print("ENTRY ORDER RESPONSE:", entry)
    stop_if_queued(entry)

    if entry.get("status") != "success":
        print(f"Entry NOT placed: {entry.get('message')}")
        return

    # STEP 3 — Wait for execution
    time.sleep(5)

    # STEP 4 to 6 — Each leg on its own: a leg that failed, or whose fill cannot be read,
    # must not leave the other one without its stop.
    missing = {"CE", "PE"}
    halted = None
    for leg in entry.get("results") or []:
        name = f"{leg.get('option_type')}"
        missing.discard(name)
        symbol, orderid = leg.get("symbol"), leg.get("orderid")
        if not orderid:
            print(
                f"{name} has NO stop: no order id ({leg.get('message') or 'unconfirmed'}). "
                "It may still have been sent. Check the order book and positions."
            )
            continue

        status = client.orderstatus(order_id=orderid, strategy="NIFTY_09DEC25_STRADDLE")
        print(f"{name} ORDERSTATUS:", status)
        data = status.get("data") or {}
        # A stop behind a leg that has not filled would open a position of its own.
        if data.get("order_status") != "complete":
            print(f"{symbol}: {name} has NO stop, not filled. Check the order book and positions.")
            continue
        try:
            filled_at = float(data.get("average_price"))
        except (TypeError, ValueError):
            filled_at = 0.0
        if not filled_at > 0:
            print(f"{symbol}: {name} has NO stop, fill price unknown. Set it yourself now.")
            continue

        trigger = round(filled_at * 1.30, 2)  # 30% stoploss
        print(f"{name} SL Trigger = {trigger}")
        try:
            response = place_stoploss_order(symbol=symbol, sl_trigger=trigger, quantity=qty)
        except SystemExit as stop:  # queued or unclear: still try the other leg
            print(f"{symbol}: check that {name} has its stop.")
            halted = stop
            continue
        if response.get("status") != "success":
            print(f"{symbol}: {name} has NO stop: {response.get('message')}")

    for name in sorted(missing):
        print(f"{name} has NO stop: the reply does not name it. Check the order book and positions.")
    if halted:
        raise halted


# =====================================
# SCHEDULER — 09:20 AM IST
# =====================================
def schedule_straddle():
    ist = pytz.timezone("Asia/Kolkata")
    scheduler = BackgroundScheduler(timezone=ist)

    scheduler.add_job(
        place_nifty_straddle_with_sl,
        trigger="cron",
        day_of_week="mon-sun",
        hour=20,
        minute=49,
        id="nifty_straddle_0920",
    )

    scheduler.start()
    print("Scheduled NIFTY 09DEC25 Straddle + SL at 20:49 AM IST (Mon–Sun)")
    return scheduler


if __name__ == "__main__":
    scheduler = schedule_straddle()

    try:
        while True:
            time.sleep(1)
    except (KeyboardInterrupt, SystemExit):
        scheduler.shutdown()
