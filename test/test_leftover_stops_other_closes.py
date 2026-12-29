"""D696 on the other full closes: a smart order to size 0 and a multi-leg exit."""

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


@pytest.mark.parametrize(("size", "warned"), [("0", True), (0, True), ("75", False), (None, False)])
def test_only_a_smart_order_to_size_zero_is_a_full_close(books, size, warned):
    assert smart._closes_position({"position_size": size}) is warned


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
