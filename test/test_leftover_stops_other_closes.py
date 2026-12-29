"""D696 on the other closes: smart orders (full and part) and a multi-leg exit."""

import pytest

from services import place_smart_order_service as smart
from services import reduce_only_service as reduce_only

CE = ("NIFTY30DEC2626000CE", "NFO", "NRML")
PE = ("NIFTY30DEC2626000PE", "NFO", "NRML")


@pytest.fixture
def books(monkeypatch):
    rows = [
        {
            "orderid": "9",
            "symbol": s,
            "exchange": "NFO",
            "product": "NRML",
            "action": "SELL",
            "quantity": 75,
            "pricetype": "SL-M",
            "order_status": "trigger pending",
        }
        for s in (CE[0], PE[0], "SBIN")
    ]
    reads = []

    def orders(*args):
        reads.append(args)
        return rows

    monkeypatch.setattr(reduce_only, "_orders", orders)
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": []}, 200),
    )
    return reads


def test_several_legs_are_named_from_one_read(books):
    body: dict = {}
    reduce_only.add_leftover_stops(body, "k", "t", "zerodha", False, legs=[CE, PE])
    assert CE[0] in body["warning"] and PE[0] in body["warning"]
    assert "SBIN" not in body["warning"]
    assert len(books) == 1


def test_no_closed_leg_names_nothing(books):
    body: dict = {}
    reduce_only.add_leftover_stops(body, "k", "t", "zerodha", False, legs=[])
    assert body == {} and not books


def _smart(monkeypatch, action, size):
    class Broker:
        @staticmethod
        def place_smartorder_api(data, auth):
            return type("R", (), {"status": 200})(), {"status": "success"}, "1"

    monkeypatch.setattr(smart, "import_broker_module", lambda name: Broker)
    monkeypatch.setattr(smart, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(smart.bus, "publish", lambda event: None)
    order = {
        "symbol": CE[0],
        "exchange": "NFO",
        "product": "NRML",
        "action": action,
        "quantity": "75",
        "position_size": size,
        "apikey": "k",
        "strategy": "s",
        "pricetype": "MARKET",
    }
    return smart.place_smart_order_with_auth(order, "t", "zerodha", dict(order))


@pytest.mark.parametrize(("size", "warned"), [("50", True), ("75", False), ("150", False)])
def test_a_smart_order_to_a_smaller_size_names_a_stop_larger_than_what_is_left(
    books, monkeypatch, size, warned
):
    ok, response, _ = _smart(monkeypatch, "SELL", size)

    assert ok
    assert ("warning" in response) is warned
    if warned:
        assert "order 9 (SELL 75 SL-M)" in response["warning"]
        assert "more than the 50 left open" in response["warning"]


def test_a_smart_order_that_grows_the_position_names_nothing(books, monkeypatch):
    ok, response, _ = _smart(monkeypatch, "BUY", "150")

    assert ok and "warning" not in response


def _sent(books_rows, action, quantity):
    """The broker's book row for the order the fake broker answers with ("1")."""
    books_rows.append(
        {"orderid": "1", "symbol": CE[0], "exchange": "NFO", "product": "NRML", "action": action,
         "quantity": quantity, "pricetype": "MARKET", "order_status": "complete"}
    )


def test_a_smart_order_that_reverses_names_the_old_sides_stop(books, monkeypatch):
    # long 75 to short 50: SELL 125, and the old SELL stop would add to the new short
    rows = reduce_only._orders()
    _sent(rows, "SELL", 125)
    ok, response, _ = _smart(monkeypatch, "SELL", "-50")

    assert ok and "order 9 (SELL 75 SL-M)" in response["warning"]


def test_a_part_close_is_read_from_the_book_not_the_requests_action(books, monkeypatch):
    _sent(reduce_only._orders(), "SELL", 25)
    ok, response, _ = _smart(monkeypatch, "BUY", "50")

    assert ok and "more than the 50 left open" in response["warning"]


def test_part_close_counts_resting_orders_together_and_gtt_legs_once(books, monkeypatch):
    gtt = {
        "trigger_id": "g1",
        "status": "active",
        "symbol": CE[0],
        "exchange": "NFO",
        "legs": [
            {"action": "SELL", "quantity": 75, "product": "NRML"},
            {"action": "SELL", "quantity": 75, "product": "NRML"},
        ],
    }
    monkeypatch.setattr(
        "services.gtt_orderbook_service.get_gtt_orderbook_with_auth",
        lambda *a, **k: (True, {"data": [gtt]}, 200),
    )

    def named(remaining, **kwargs):
        return reduce_only.leftover_stops(
            "k", "t", "zerodha", False, *CE, side="SELL", remaining=remaining, **kwargs
        )

    assert named(150) == ""  # order 75 and one GTT leg 75
    assert "order 9" in named(149) and "GTT g1" in named(149)
    assert named(75, sent=frozenset({"9"})) == ""  # the close itself is not a leftover


def test_a_live_smart_order_to_zero_warns(books, monkeypatch):
    class Broker:
        @staticmethod
        def place_smartorder_api(data, auth):
            return type("R", (), {"status": 200})(), {"status": "success"}, "1"

    monkeypatch.setattr(smart, "import_broker_module", lambda name: Broker)
    monkeypatch.setattr(smart, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(smart.bus, "publish", lambda event: None)
    order = {
        "symbol": CE[0],
        "exchange": "NFO",
        "product": "NRML",
        "action": "SELL",
        "quantity": "75",
        "position_size": "0",
        "apikey": "k",
        "strategy": "s",
        "pricetype": "MARKET",
    }

    ok, response, status = smart.place_smart_order_with_auth(order, "t", "zerodha", dict(order))

    assert (ok, status) == (True, 200)
    assert "order 9 (SELL 75 SL-M)" in response["warning"]
