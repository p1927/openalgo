"""Live basket, split and options multi-order, walked with fake brokers (Trade holds-live-walk)."""

import contextlib
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.basket_order_service as basket
import services.options_multiorder_service as multi
import services.pending_order_execution_service as execution
import services.place_order_service as place
import services.reduce_only_service as reduce_only
import services.split_order_service as split
import utils.freeze_slices as slices


class Broker:
    """Records what reaches the plugin."""

    def __init__(self, reply=None):
        self.sent = []
        self.reply = reply

    def place_order_api(self, order, auth):
        self.sent.append((order["symbol"], order["action"], order["quantity"]))
        if self.reply:
            return self.reply()
        return SimpleNamespace(status=200), {"status": "success"}, f"id{len(self.sent)}"


@pytest.fixture
def live(monkeypatch, module_sleep):
    broker = Broker()
    for module in (basket, split, multi, place):
        monkeypatch.setattr(module, "get_analyze_mode", lambda: False)
    for module in (basket, split, place):
        monkeypatch.setattr(module, "import_broker_module", lambda name: broker)
        monkeypatch.setattr(module.bus, "publish", lambda event: None)
    module_sleep(split, lambda s: None)
    return broker


def _leg(action, symbol="NIFTYX", quantity=75):
    return {
        "symbol": symbol,
        "exchange": "NFO",
        "product": "NRML",
        "action": action,
        "quantity": quantity,
        "pricetype": "MARKET",
    }


def _split(**more):
    return {**_leg("BUY", quantity=150), "splitsize": 75, "strategy": "s", **more}


def test_a_lower_case_action_reaches_the_plugin_in_capitals(live):
    """Tradejini sends anything that is not "BUY" as a sell, and the REST schema accepts "buy"."""
    basket.process_basket_order_with_auth(
        {"strategy": "s", "orders": [_leg("buy")]}, "auth", "tradejini", {}
    )
    split.split_order_with_auth(_split(action="buy"), "auth", "tradejini", {})

    assert [action for _, action, _ in live.sent] == ["BUY", "BUY", "BUY"]


def test_a_split_slice_whose_reply_was_lost_is_marked_unknown(live, monkeypatch):
    monkeypatch.setattr(split, "watch_for_unanswered_writes", lambda: contextlib.nullcontext(["x"]))
    # The plugin caught the timeout itself and reported an ordinary refusal.
    live.reply = lambda: (
        SimpleNamespace(status=200),
        {"status": "error", "message": "timed out"},
        None,
    )

    _, response, _ = split.split_order_with_auth(_split(), "auth", "zerodha", {})

    assert [r.get("outcome_unknown") for r in response["results"]] == [True, True]


def test_a_crypto_split_sends_the_fraction_it_was_asked_for(live):
    order = _split(symbol="BTCUSDT", exchange="CRYPTO", quantity=2.5, splitsize=1)

    _, response, _ = split.split_order_with_auth(order, "auth", "deltaexchange", {})

    assert [float(q) for _, _, q in live.sent] == [1, 1, 0.5]
    assert response["total_quantity"] == 2.5


def test_a_split_off_crypto_refuses_a_fraction_instead_of_cutting_it(live):
    ok, _, status = split.split_order_with_auth(_split(quantity=150.5), "auth", "zerodha", {})

    assert not ok and status == 400 and live.sent == []


@pytest.fixture
def short_book(monkeypatch, live):
    """3600 short, freeze 1800, lot 75: the buy-back goes in two slices."""
    reduce_only.reset_recent()
    monkeypatch.setattr(slices, "get_freeze_qty_for_option", lambda s, e: 1800)
    monkeypatch.setattr(slices, "_lot_size", lambda s, e: 75)
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: False)
    monkeypatch.setattr("database.auth_db.get_username_by_apikey", lambda key: "u")
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(
        reduce_only,
        "_positions",
        lambda *a: [{"symbol": "NIFTYX", "exchange": "NFO", "product": "NRML", "quantity": -3600}],
    )
    monkeypatch.setattr(reduce_only, "name_stops_after_partial", lambda *a: None)
    monkeypatch.setattr(multi, "get_underlying_ltp", lambda *a: (True, 24000.0, ""))
    monkeypatch.setattr("utils.order_outcome.FILL_WAITS_S", (0.0,))
    monkeypatch.setattr(
        "services.orderstatus_service.get_order_status",
        lambda data, **kw: (
            True,
            {"data": {"order_status": "complete" if data["orderid"] == "id1" else "open"}},
            200,
        ),
    )
    yield live
    reduce_only.reset_recent()


@pytest.mark.parametrize("splitsize", [0, 3600])
def test_a_multi_order_sell_waits_for_every_slice_of_the_buy_back(short_book, splitsize):
    data = {
        "underlying": "NIFTY",
        "exchange": "NSE_INDEX",
        "strategy": "s",
        "legs": [
            {**_leg("BUY", quantity=3600), "option_type": "CE", "splitsize": splitsize},
            {**_leg("SELL", symbol="NIFTYY"), "option_type": "CE"},
        ],
    }

    _, response, _ = multi.process_multiorder_with_auth(data, "auth", "zerodha", "k", dict(data))

    assert [symbol for symbol, _, _ in short_book.sent] == ["NIFTYX", "NIFTYX"]
    assert response["results"][1]["status"] == "error"


def test_the_later_slices_of_an_exit_are_not_called_leftovers():
    response = {"results": [{"orderid": "id1", "orderids": ["id1", "id2"]}]}

    assert reduce_only._sent_ids(response) == {"id1", "id2"}


def test_an_approved_sliced_order_records_every_slice_id(monkeypatch):
    from test_pending_order_execution_service import _configure_execution

    updates = _configure_execution(monkeypatch, "placeorder", _leg("BUY", quantity=3600), "zerodha")
    monkeypatch.setattr(
        place,
        "place_order",
        lambda **kw: (True, {"status": "success", "orderid": "a", "orderids": ["a", "b"]}, 200),
    )

    execution.execute_approved_order(7)

    assert updates[-1][1] == "a,b"


def test_a_split_leg_with_a_refused_slice_is_not_reported_placed(live, monkeypatch):
    events = []
    monkeypatch.setattr(multi.bus, "publish", events.append)
    monkeypatch.setattr(multi, "get_underlying_ltp", lambda *a: (True, 24000.0, ""))

    def reply():  # the broker refuses the second send only
        if len(live.sent) == 2:
            return SimpleNamespace(status=400), {"status": "error", "message": "RMS: margin"}, None
        return SimpleNamespace(status=200), {"status": "success"}, f"id{len(live.sent)}"

    live.reply = reply
    leg = {**_leg("BUY", quantity=130), "splitsize": 65, "option_type": "CE"}
    data = {
        "underlying": "NIFTY",
        "exchange": "NSE_INDEX",
        "strategy": "s",
        "legs": [leg, {**leg, "symbol": "NIFTYY", "option_type": "PE"}],
    }

    _, response, _ = multi.process_multiorder_with_auth(data, "auth", "zerodha", "k", dict(data))

    short, whole = response["results"]
    assert (short["status"], whole["status"]) == ("error", "success")
    assert "65 of 130 placed" in short["message"] and "RMS: margin" in short["message"]
    assert (events[-1].successful_legs, events[-1].failed_legs) == (1, 1)
