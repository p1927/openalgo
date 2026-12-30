"""Every plugin's order book, on fake rows: one status vocabulary, and a fill that is never invented or lost.

Each row runs the order book service with the plugin's own mapping. A broker word here is one the plugin's own
mapping or order-update adapter names (XTS words: the sibling XTS plugins'); no broker is contacted. A status
nobody knows reads as none of complete, cancelled or rejected. A filled quantity the broker does not state is
left out (never 0, never the ordered quantity); one it states stays, on a cancelled order too.
"""

import importlib

import pytest

from database import settings_db
from services import orderbook_service

QTY, PART = 75, 25
FINAL = {"complete", "cancelled", "rejected"}

XTS = ["compositedge", "fivepaisaxts", "ibulls", "iifl", "jainamxts", "rmoney", "wisdom"]


def _plain(status_key, qty_key, fill_key, id_key="orderid", **extra):
    """A row builder for a plugin whose book rows reach the mapping as the broker sends them."""

    def row(status, filled):
        out = {status_key: status, qty_key: QTY, id_key: "1", **extra}
        if fill_key and filled is not None:
            out[fill_key] = filled
        return out

    return row


def _delta(status, filled):
    row = {"state": status, "size": QTY, "id": "1", "order_type": "limit_order", "product_id": 1}
    if filled not in (None, ""):
        row["unfilled_size"] = QTY - filled
    return row


def _nubra(status, filled):
    row = {"_bucket": status, "orderQty": QTY, "intentOrderId": 1}
    if filled is not None:
        row["filledQty"] = filled
    return row


def _aliceblue(status, filled):
    row = {
        "orderStatus": status,
        "quantity": QTY,
        "brokerOrderId": "1",
        "transactionType": "BUY",
        "orderType": "MARKET",
    }
    if filled is not None:
        row["filledQuantity"] = filled
    return importlib.import_module("broker.aliceblue.mapping.order_data").normalize_order(row)


def _pocketful(status, filled):
    row = {
        "order_status": status,
        "quantity": QTY,
        "oms_order_id": "1",
        "_pocketful_book": "completed",
    }
    if filled is not None:
        row["filled_quantity"] = filled
    return row


def _tradejini(status, filled):
    data = {"status": status, "quantity": QTY, "order_id": "1"}
    if filled is not None:
        data["fill_quantity"] = filled
    return {"data": data}


def _listed(rows):
    return rows


def _data(rows):
    return {"data": rows}


def _stat_ok(rows):
    return {"stat": "Ok", "data": rows}


def _buckets(rows):
    return {"orders": {rows[0]["_bucket"]: rows}}


# words: complete, resting, stop awaiting trigger, rejected, cancelled, expired; None = the plugin names none.
# filled: whether the plugin's book states a filled quantity this repository knows the name of.
LOWER = ("complete", "open", "trigger pending", "rejected", "cancelled", None)
XTS_WORDS = ("Filled", "New", "Trigger Pending", "Rejected", "Cancelled", None)
BROKERS = {
    "aliceblue": (
        ("complete", "new", "trigger_pending", "rejected", "canceled", None),
        _aliceblue,
        _listed,
        False,
        True,
    ),
    "angel": (
        ("executed", "open pending", "trigger pending", "rejected", "cancelled", None),
        _plain("status", "quantity", "filledshares", transactiontype="BUY"),
        _data,
        False,
        True,
    ),
    "arrow": (
        (
            "COMPLETE",
            "AFTER_MARKET_ORDER_REQ_RECEIVED",
            "TRIGGER_PENDING",
            "REJECTED",
            "CANCELLED",
            None,
        ),
        _plain("orderStatus", "quantity", "cumulativeFillQty", "orderNo"),
        _listed,
        False,
        True,
    ),
    "coindcx": (
        LOWER,
        _plain("orderStatus", "quantity", "filledQuantity", "orderId"),
        _listed,
        False,
        True,
    ),
    "definedge": (
        ("COMPLETE", "NEW", "TRIGGER_PENDING", "REJECTED", "CANCELED", None),
        _plain("order_status", "quantity", "filled_qty", "order_id"),
        _listed,
        False,
        True,
    ),
    "deltaexchange": (
        ("closed", "pending", None, "rejected", "cancelled", None),
        _delta,
        _listed,
        True,
        False,
    ),
    "dhan": (
        ("TRADED", "TRANSIT", "TRIGGER_PENDING", "REJECTED", "CANCELLED", "EXPIRED"),
        _plain(
            "orderStatus",
            "quantity",
            "filledQty",
            "orderId",
            orderType="LIMIT",
            transactionType="BUY",
        ),
        _listed,
        False,
        True,
    ),
    "dhan_sandbox": (
        ("TRADED", "PART_TRADED", "TRIGGER_PENDING", "REJECTED", "CANCELLED", "EXPIRED"),
        _plain(
            "orderStatus",
            "quantity",
            "filledQty",
            "orderId",
            orderType="LIMIT",
            transactionType="BUY",
        ),
        _listed,
        False,
        True,
    ),
    "fivepaisa": (
        ("Fully Executed", "Xmitted", None, "Rejected By Exch", "Cancelled", None),
        _plain("OrderStatus", "Qty", "TradedQty", "BrokerOrderId", BuySell="B"),
        _listed,
        False,
        True,
    ),
    "fyers": (
        (2, 6, 4, 5, 1, 7),
        _plain("status", "qty", "filledQty", "id", side=1),
        _listed,
        False,
        True,
    ),
    "groww": (
        ("EXECUTED", "ACKED", None, "FAILED", "CANCELLED", None),
        _plain("order_status", "quantity", "filled_quantity", "groww_order_id"),
        _data,
        True,
        True,
    ),
    "iiflcapital": (
        ("EXECUTED", "PUT ORDER REQ RECEIVED", "TRIGGER_PENDING", "FAILED", "CANCELED", None),
        _plain("orderStatus", "quantity", "filledQuantity", "brokerOrderId"),
        _listed,
        False,
        True,
    ),
    "indmoney": (
        (
            "SUCCESS",
            "PARTIALLY FILLED",
            "SL-PENDING",
            "ABORTED",
            "PARTIALLY FILLED - CANCELLED",
            "EXPIRED",
        ),
        _plain("orderStatus", "quantity", "filled_qty", "orderId"),
        _listed,
        False,
        True,
    ),
    "kotak": (
        ("complete", "open", "trigger pending", "rejected", "cancelled", None),
        _plain("ordSt", "qty", "fldQty", "nOrdNo", trnsTp="B"),
        _listed,
        False,
        True,
    ),
    "motilal": (
        ("Traded", "Confirm", None, "Error", "Cancel", None),
        _plain("orderstatus", "orderqty", "qtytradedtoday", "uniqueorderid", buyorsell="BUY"),
        _listed,
        False,
        True,
    ),
    "mstock": (
        ("Traded", "O-Modified", "Trigger Pending", "Rejected", "O-Cancelled", None),
        _plain("status", "quantity", "filledshares", transactiontype="BUY"),
        _listed,
        False,
        True,
    ),
    "nubra": (
        ("executed", "open", None, "rejected", "cancelled", "expired"),
        _nubra,
        _buckets,
        True,
        True,
    ),
    "nuvama": (
        ("complete", "validation pending", "trigger pending", "rejected", "cancelled", None),
        _plain("sts", "ntQty", "flQty", "ordID"),
        lambda rows: {"data": {"ord": rows}},
        True,
        True,
    ),
    "paytm": (
        ("Successful", "Open", "Pending", "Rejected", "Cancelled", None),
        _plain("display_status", "quantity", None, "order_no", txn_type="B"),
        _listed,
        False,
        False,
    ),
    "pocketful": (
        ("COMPLETE", None, None, "REJECTED", "CANCELLED", None),
        _pocketful,
        _listed,
        False,
        True,
    ),
    "rupeezy": (
        ("EXECUTED", "OMSXMITTED", "TRIGGER PENDING", "REJECTED", "CANCELLED", None),
        _plain("status", "total_quantity", "traded_quantity", "order_id", exchange="NSE_EQ"),
        _data,
        True,
        True,
    ),
    "sahi": (
        ("Completed", "OpenPartial", "AwaitingTrigger", "Rejected", "PartialFilled", None),
        _plain("status", "qty", "filled_qty", "order_id", txn_type="B", order_type="LIMIT"),
        _listed,
        True,
        True,
    ),
    "samco": (
        ("executed", "after market order req received", None, "rejected", "cancelled", None),
        _plain(
            "orderStatus", "totalQuanity", "filledQuantity", "orderNumber", transactionType="BUY"
        ),
        _listed,
        False,
        True,
    ),
    "tradejini": (
        ("traded", "pending", "trigger pending", "rejected", "canceled", None),
        _tradejini,
        _stat_ok,
        True,
        True,
    ),
    "upstox": (
        ("complete", "validation pending", "trigger pending", "rejected", "cancelled", None),
        _plain("status", "quantity", "filled_quantity", "order_id", transaction_type="BUY"),
        _listed,
        False,
        True,
    ),
    "zerodha": (
        ("COMPLETE", "OPEN", None, "REJECTED", "CANCELLED", None),
        _plain(
            "status",
            "quantity",
            "filled_quantity",
            "order_id",
            transaction_type="BUY",
            exchange="NSE",
            tradingsymbol="SBIN",
        ),
        _data,
        True,
        True,
    ),
}
for _broker in XTS:
    BROKERS[_broker] = (
        XTS_WORDS,
        _plain("OrderStatus", "OrderQuantity", "CumulativeQuantity", "AppOrderID", OrderSide="BUY"),
        _listed,
        False,
        True,
    )
# Part filled and still working, in the broker's own word.
PARTLY_WORKING = {
    "rmoney": "PartiallyFilled",
    "wisdom": "PartiallyFilled",
    "compositedge": "PartiallyFilled",
    "indmoney": "PARTIALLY FILLED",
    "coindcx": "open",
    "dhan": "PART_TRADED",
    "dhan_sandbox": "PART_TRADED",
}


def _read(monkeypatch, broker, status, filled):
    _words, row, book, real_map, _states_fill = BROKERS[broker]
    module = importlib.import_module(f"broker.{broker}.mapping.order_data")
    for name in ("get_symbol", "get_oa_symbol", "get_symbol_info", "oa_symbol_for"):
        if hasattr(module, name):
            monkeypatch.setattr(module, name, lambda *a, **k: None)
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        orderbook_service,
        "import_broker_module",
        lambda _name: {
            "get_order_book": lambda _auth: book([row(status, filled)]),
            "map_order_data": module.map_order_data
            if real_map
            else (
                lambda order_data: (
                    order_data.get("data") if isinstance(order_data, dict) else order_data
                )
            ),
            "calculate_order_statistics": module.calculate_order_statistics,
            "transform_order_data": module.transform_order_data,
        },
    )
    success, response, _code = orderbook_service.get_orderbook_with_auth("token", broker)
    assert success, response
    (out,) = response["data"]["orders"]
    return out


@pytest.mark.parametrize("broker", sorted(BROKERS))
def test_status_words_are_the_openalgo_vocabulary(monkeypatch, broker):
    wanted = ("complete", "open", "trigger pending", "rejected", "cancelled", "cancelled")
    got = {}
    for word, want in zip(BROKERS[broker][0], wanted, strict=True):
        if word is None:
            continue
        status = _read(monkeypatch, broker, word, None)["order_status"]
        # A working stop may be shown as open: it is live either way.
        if status != want and not (want == "trigger pending" and status == "open"):
            got[word] = status
    if broker in PARTLY_WORKING:
        status = _read(monkeypatch, broker, PARTLY_WORKING[broker], PART)["order_status"]
        if status != "open":
            got[PARTLY_WORKING[broker]] = status
    assert got == {}


@pytest.mark.parametrize("broker", sorted(BROKERS))
@pytest.mark.parametrize("word", ["zz_new_state", "unexecuted", ""])
def test_a_status_nobody_knows_is_not_final(monkeypatch, broker, word):
    if broker == "fyers":
        word = 99
    if broker == "nubra" and not word:
        pytest.skip("nubra's status is the bucket the row was listed in")
    assert _read(monkeypatch, broker, word, None).get("order_status") not in FINAL


@pytest.mark.parametrize("broker", sorted(BROKERS))
def test_a_cancel_keeps_the_filled_quantity_the_broker_states(monkeypatch, broker):
    if not BROKERS[broker][4]:
        pytest.skip("no filled quantity field of this broker's book is known")
    cancelled = BROKERS[broker][0][4]
    assert _read(monkeypatch, broker, cancelled, PART).get("filled_quantity") == PART


@pytest.mark.parametrize("broker", sorted(BROKERS))
@pytest.mark.parametrize("blank", [None, ""])
def test_a_filled_quantity_nobody_states_is_left_out(monkeypatch, broker, blank):
    cancelled = BROKERS[broker][0][4]
    out = _read(monkeypatch, broker, cancelled, blank)
    assert out.get("filled_quantity") is None


def test_delta_reads_a_fill_from_the_unfilled_size_but_not_on_a_cancel(monkeypatch):
    assert _read(monkeypatch, "deltaexchange", "open", PART)["filled_quantity"] == PART
    assert "filled_quantity" not in _read(monkeypatch, "deltaexchange", "cancelled", PART)


def test_strategy_recovery_reads_the_same_words_as_the_book():
    from services.strategy_module.recovery import normalise_order_status

    words = ("Fully Executed", "SUCCESS", "trigger-pending", "transit", "Error", "zz_new_state")
    want = ["complete", "complete", "open", "pending", "rejected", "open"]
    assert [normalise_order_status(w) for w in words] == want
