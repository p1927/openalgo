"""A trade-book row says ``order_time`` when its time is, or may be, the order's and not the fill's."""

import importlib

import pytest

NOREN = ("flattrade", "shoonya", "zebu", "tradesmart")
XTS = ("compositedge", "iifl", "ibulls", "jainamxts", "rmoney", "wisdom")


@pytest.mark.parametrize(
    "broker, row, marked",
    [
        *((b, {"OrderGeneratedDateTime": "30-12-2026 10:00:00"}, True) for b in XTS),
        *((b, {"LastExecutionTransactTime": "30-12-2026 10:00:00"}, False) for b in XTS),
        ("upstox", {"exchange_timestamp": "30-Dec-2026 10:00:00", "order_timestamp": "2026-12-30 09:00:00"}, False),
        ("fivepaisaxts", {"LastExecutionTransactTime": "30-12-2026 10:00:00"}, False),
        ("fivepaisaxts", {"OrderGeneratedDateTime": "30-12-2026 10:00:00"}, True),
        ("upstox", {"order_timestamp": "2026-12-30 10:00:00"}, True),
        ("paytm", {"order_date_time": "30-12-2026 10:00:00", "display_status": "Successful"}, True),
        ("mstock", {"ORDER_DATE_TIME": "30-12-2026 10:00:00"}, True),
        ("fyers", {"orderDateTime": "30-Dec-2026 10:00:00"}, True),
        *(
            (b, {"fltm": "30-12-2026 10:00:00", "norentm": "09:59:00 30-12-2026"}, False)
            for b in NOREN
        ),
        *((b, {"norentm": "09:59:00 30-12-2026"}, True) for b in NOREN),
        *(
            (b, {"fltm": "01-01-1980 00:00:00", "norentm": "09:59:00 30-12-2026"}, True)
            for b in NOREN
        ),
        ("tradejini", {"time": "2026-12-30 10:00:00"}, True),
        ("zerodha", {"fill_timestamp": "2026-12-30 10:00:00"}, False),
        ("zerodha", {"order_timestamp": "2026-12-30 10:00:00"}, True),
        ("arrow", {"fillTime": "10:00:00"}, False),
        ("arrow", {"orderTime": "10:00:00"}, True),
        ("nuvama", {"flDt": "30/12/2026", "flTim": "10:00:00"}, False),
        ("nuvama", {"ordTim": "30/12/2026 10:00:00"}, True),
        ("pocketful", {"exchange_time": 1798605000}, False),
        ("pocketful", {"order_entry_time": 1798605000}, True),
        ("iiflcapital", {"fillTimestamp": "30-Dec-2026 10:00:00"}, False),
        ("iiflcapital", {"brokerUpdateTime": "30-Dec-2026 10:00:00"}, True),
        ("aliceblue", {"Filltime": "10:00:00"}, False),
        ("aliceblue", {"Filltime": "10:00:00", "order_time": True}, True),
        ("nubra", {"filltime": "2026-12-30 10:00:00"}, False),
        ("nubra", {"filltime": "2026-12-30 10:00:00", "order_time": True}, True),
    ],
)
def test_the_row_says_when_its_time_is_the_orders(broker, row, marked):
    mapping = importlib.import_module(f"broker.{broker}.mapping.order_data")
    [trade] = mapping.transform_tradebook_data([row])
    assert bool(trade.get("order_time")) is marked
    assert trade["timestamp"]


def test_aliceblue_marks_an_order_time_and_pads_a_bare_hour():
    mapping = importlib.import_module("broker.aliceblue.mapping.order_data")
    assert mapping.normalize_trade({"orderTime": "10:00:00"})["order_time"] is True
    assert "order_time" not in mapping.normalize_trade({"fillTimestamp": "10:00:00"})
    [trade] = mapping.transform_tradebook_data([{"Filltime": "9:20:00"}])
    assert trade["timestamp"].endswith(" 09:20:00")


def test_nubra_marks_a_time_that_is_not_a_fill_time(monkeypatch):
    mapping = importlib.import_module("broker.nubra.mapping.order_data")
    monkeypatch.setattr(mapping, "_resolve_symbol", lambda order: ("X", "NFO", 1))
    monkeypatch.setattr(mapping, "_require_read", lambda data: None)
    monkeypatch.setattr(mapping, "flatten_order_buckets", lambda data: data)
    at = "2026-12-30T04:30:00Z"
    filled, updated = mapping.map_trade_data(
        [{"filledQty": 1, "timestamps": {key: at}} for key in ("filledAt", "lastUpdatedAt")]
    )
    assert "order_time" not in filled and updated["order_time"] is True


@pytest.mark.parametrize(
    "broker, shown",
    [
        ("flattrade", "10:00:00 30-12-2026"),
        ("tradesmart", "10:00:00 30-12-2026"),
        ("shoonya", "10:00:00"),
        ("zebu", "10:00:00"),
    ],
)
def test_a_noren_trade_is_timed_by_its_fill_in_the_layout_the_book_already_used(broker, shown):
    mapping = importlib.import_module(f"broker.{broker}.mapping.order_data")
    row = {"fltm": "30-12-2026 10:00:00", "norentm": "09:59:00 30-12-2026"}
    [trade] = mapping.transform_tradebook_data([row])
    assert trade["timestamp"] == shown
