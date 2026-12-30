"""Trade: a live close of one symbol closes only that symbol, a second Close All sends nothing while one is
under way, and an exit cut without a known lot size says so."""

import sys
import threading
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  loads the services in the order the app does

# isort: split

import services.close_position_service as closing
import services.place_smart_order_service as smart
import services.reduce_only_service as reduce_only
import utils.freeze_slices as freeze

CE_LONG, CE_SHORT = "NIFTY30DEC2626100CE", "NIFTY30DEC2626000CE"


class Broker:
    """A plugin that records what it is asked to send."""

    def __init__(self):
        self.closed_all = 0
        self.smart: list[dict] = []
        self.during_close_all = lambda: None
        self.fail: BaseException | None = None

    def close_all_positions(self, _key, _auth):
        self.during_close_all()
        if self.fail:
            raise self.fail
        self.closed_all += 1
        return {"status": "success"}, 200

    def place_smartorder_api(self, data, _auth):
        self.smart.append(dict(data))
        return SimpleNamespace(status=200), {"status": "success"}, "77"


@pytest.fixture
def broker(monkeypatch):
    plugin = Broker()
    monkeypatch.setattr(closing, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(smart, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(closing, "import_broker_module", lambda _name: plugin)
    monkeypatch.setattr(smart, "import_broker_module", lambda _name: plugin)
    monkeypatch.setattr(closing, "add_leftover_stops", lambda *a, **k: None)
    monkeypatch.setattr(reduce_only, "add_leftover_stops", lambda *a, **k: None)
    return plugin


def _close(**position):
    return closing.close_position_with_auth(position, "token", "zerodha", {"apikey": "k", **position})


def _holding(monkeypatch, **quantities):
    rows = [
        {"symbol": s, "exchange": "NFO", "product": "MIS", "quantity": q} for s, q in quantities.items()
    ]
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: rows)


def test_a_live_close_of_one_symbol_closes_only_it(broker):
    ok, response, status = _close(symbol="SBIN", exchange="NSE", product="MIS", strategy="flow")

    assert (ok, status, response["orderid"], broker.closed_all) == (True, 200, "77", 0)
    (order,) = broker.smart
    assert (order["symbol"], order["exchange"], order["product"]) == ("SBIN", "NSE", "MIS")
    assert (order["position_size"], order["quantity"], order["pricetype"]) == ("0", "0", "MARKET")


def test_a_filter_without_all_three_parts_sends_nothing(broker):
    ok, response, status = _close(exchange="NFO")

    assert (ok, status, broker.closed_all, broker.smart) == (False, 400, 0, [])


def test_one_close_does_not_sell_the_long_that_covers_a_short(broker, monkeypatch):
    _holding(monkeypatch, **{CE_LONG: 65, CE_SHORT: -65})

    ok, response, status = _close(symbol=CE_LONG, exchange="NFO", product="MIS")

    assert (ok, status, broker.smart) == (False, 409, [])
    assert "covers a short" in response["message"]
    # The buy-back itself, and a long that covers nothing, go.
    assert _close(symbol=CE_SHORT, exchange="NFO", product="MIS")[0]
    _holding(monkeypatch, **{CE_LONG: 65})
    assert _close(symbol=CE_LONG, exchange="NFO", product="MIS")[0]
    assert [o["symbol"] for o in broker.smart] == [CE_SHORT, CE_LONG]


def test_a_second_close_all_sends_nothing_while_the_first_is_under_way(broker):
    seconds = []

    def press_again():
        # Lands between the first one's read of the positions and its sends.
        broker.during_close_all = lambda: None
        other = threading.Thread(target=lambda: seconds.append(_close()))
        other.start()
        other.join(5)
        # A single close is not held back by it.
        assert _close(symbol="SBIN", exchange="NSE", product="MIS")[0]

    broker.during_close_all = press_again

    assert _close()[0]
    ((ok, response, status),) = seconds
    assert (ok, status, broker.closed_all) == (False, 409, 1)
    assert "already under way" in response["message"]
    assert _close()[0] and broker.closed_all == 2


@pytest.mark.parametrize("error", [RuntimeError("boom"), TimeoutError(), SystemExit()])
def test_a_close_all_that_fails_does_not_keep_the_next_one_out(broker, error):
    broker.fail = error
    try:
        assert not _close()[0]
    except SystemExit:  # what a killed worker thread or greenlet raises past `except Exception`
        pass
    broker.fail = None

    assert _close()[0] and broker.closed_all == 1


@pytest.mark.parametrize(("lot", "said"), [(0, True), (65, False)])
def test_a_refused_slice_says_when_the_lot_size_was_unknown(monkeypatch, lot, said):
    monkeypatch.setattr(freeze, "get_symbol_info", lambda *a: SimpleNamespace(lotsize=lot))
    order = {"symbol": CE_LONG, "exchange": "NFO", "quantity": 3600}

    def refuse(data, _auth):
        return SimpleNamespace(status=400), {"message": "bad quantity"}, None

    _res, live, _id = freeze.send_exit_slices(refuse, order, "token", [1800, 1800])
    _ok, paper, _status = freeze.place_paper_slices(
        lambda data: (False, {"message": "bad quantity"}, 400), order, [1800, 1800]
    )

    for message in (live["message"], paper["message"]):
        assert message.startswith("bad quantity")
        assert ("lot size" in message) is said
