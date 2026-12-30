"""Trade D747: a second Close All does not send an exit again while the first may still be on its way,
and neither Close All, a Scalping stop nor the agent's close sells a long that covers a held short."""

from types import SimpleNamespace
from typing import Any

import pytest

import restx_api  # noqa: F401  loads the services in the order the app does

# isort: split

import services.close_position_service as closing
import services.reduce_only_service as reduce_only
import utils.order_outcome as order_outcome
from utils.freeze_slices import place_exit
from utils.square_off import SquareOff

LONG, SHORT = "NIFTY30DEC2626100CE", "NIFTY30DEC2626000CE"


class Broker:
    """A live account whose position book is as late as the test leaves it."""

    def __init__(self):
        self.positions = {SHORT: -65, LONG: 65}
        self.sent: list[tuple[str, str, int]] = []
        self.book: list[dict] = []
        self.answers: dict[str, list] = {}  # symbol -> what its next orders get
        self.fills_as = "complete"

    def place_order_api(self, data, _auth):
        symbol, action = data["symbol"], data["action"]
        outcome = (self.answers.get(symbol) or ["ok"]).pop(0)
        if outcome == "refused":
            return SimpleNamespace(status=400), {"status": "error", "message": "margin"}, None
        self.sent.append((symbol, action, int(data["quantity"])))
        orderid = str(len(self.sent))
        self.book.append(
            {**data, "orderid": orderid, "order_status": self.fills_as, "filled_quantity": 0}
        )
        if outcome == "lost":
            raise TimeoutError
        return SimpleNamespace(status=200), {"status": "success", "orderid": orderid}, orderid

    def close_all_positions(self, _key, auth):
        book = SquareOff(list(self.positions.items()), lambda r: r[1], lambda r: "NFO")
        for symbol, quantity in book:
            if not quantity:
                continue
            payload = {
                "symbol": symbol,
                "exchange": "NFO",
                "product": "MIS",
                "action": "SELL" if quantity > 0 else "BUY",
                "quantity": str(abs(quantity)),
                "pricetype": "MARKET",
            }
            try:
                _res, _response, orderid = place_exit(self.place_order_api, payload, auth)
            except TimeoutError:
                orderid = None
            book.sent(orderid)
        if book.refused:
            return {"status": "error", "message": book.problem()}, 500
        return {"status": "success"}, 200


@pytest.fixture
def broker(monkeypatch):
    plugin = Broker()
    reduce_only.reset_recent()
    monkeypatch.setattr(closing, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(closing, "import_broker_module", lambda _name: plugin)
    monkeypatch.setattr(closing, "add_leftover_stops", lambda *a, **k: None)
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [dict(r) for r in plugin.book])
    monkeypatch.setattr(order_outcome, "FILL_WAITS_S", (0.0,))
    yield plugin
    reduce_only.reset_recent()


def _close_all():
    return closing.close_position_with_auth({}, "token", "zerodha", {"apikey": "k"})


def test_a_second_close_all_before_the_book_moves_sends_nothing(broker):
    assert _close_all()[0]
    assert broker.sent == [(SHORT, "BUY", 65), (LONG, "SELL", 65)]

    ok, response, status = _close_all()

    assert (ok, status, len(broker.sent)) == (False, 409, 2)
    assert f"{SHORT}: not sent again" in response["message"]
    assert f"{LONG}: not sent again" in response["message"]


@pytest.mark.parametrize("ended", ["rejected", "cancelled"])
def test_an_exit_the_order_book_shows_dead_is_sent_again(broker, ended):
    broker.positions = {LONG: 65}
    assert _close_all()[0]
    broker.book[0]["order_status"] = ended

    assert _close_all()[0]
    assert broker.sent == [(LONG, "SELL", 65)] * 2


def test_a_refused_exit_is_sent_again_at_once(broker):
    broker.positions = {LONG: 65}
    broker.answers[LONG] = ["refused"]
    assert not _close_all()[0]

    assert _close_all()[0]
    assert broker.sent == [(LONG, "SELL", 65)]


def test_an_exit_with_no_answer_is_held_for_the_window_only(broker, monkeypatch):
    broker.positions = {LONG: 65}
    broker.answers[LONG] = ["lost"]
    broker.book, now = [], 1000.0
    monkeypatch.setattr(reduce_only.time, "monotonic", lambda: now)
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    assert not _close_all()[0]

    assert not _close_all()[0] and len(broker.sent) == 1
    now += reduce_only.RECENT_SEND_SECONDS + 1
    assert _close_all()[0] and len(broker.sent) == 2


def test_an_unreadable_order_book_holds_only_what_was_just_sent(broker, monkeypatch):
    broker.positions = {LONG: 65}
    assert _close_all()[0]

    def unreadable(*_a):
        raise RuntimeError("down")

    monkeypatch.setattr(reduce_only, "_orders", unreadable)
    broker.positions = {LONG: 65, "SBIN": 10}

    assert not _close_all()[0]
    assert broker.sent == [(LONG, "SELL", 65), ("SBIN", "SELL", 10)]


@pytest.mark.parametrize("state", ["rejected", "open"])
def test_close_all_keeps_the_long_until_the_buy_back_is_filled(broker, state):
    broker.fills_as = state

    ok, response, _status = _close_all()

    assert not ok and broker.sent == [(SHORT, "BUY", 65)]
    assert f"{LONG}: not sold" in response["message"]
    if state == "open":  # still resting: neither is sent again, and the long stays
        assert not _close_all()[0] and len(broker.sent) == 1
        broker.book[0]["order_status"] = "complete"
        _close_all()
        assert broker.sent == [(SHORT, "BUY", 65), (LONG, "SELL", 65)]


def test_a_long_of_another_option_side_is_not_held(broker):
    put = "NIFTY30DEC2626000PE"
    broker.positions = {SHORT: -65, put: 65}
    broker.fills_as = "open"

    _close_all()

    assert broker.sent == [(SHORT, "BUY", 65), (put, "SELL", 65)]


def test_the_agent_close_does_not_sell_a_covering_long(monkeypatch):
    import database.auth_db as auth_db
    import database.settings_db as settings_db
    import services.place_smart_order_service as smart
    from services.agent.tools.orders import OrdersToolkit

    rows = [
        {"symbol": s, "exchange": "NFO", "product": "MIS", "quantity": q}
        for s, q in ((SHORT, -65), (LONG, 65))
    ]
    monkeypatch.setattr(reduce_only, "_positions", lambda *a: rows)
    monkeypatch.setattr(auth_db, "get_auth_token_broker", lambda *_: ("token", "zerodha"))
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    sent = []
    monkeypatch.setattr(smart, "place_smart_order", lambda **k: sent.append(k))
    tools: Any = SimpleNamespace(
        api_key="k", strategy="agent", _open_position_quantity=lambda *a: 65
    )
    tools._covering_refusal = lambda *a: OrdersToolkit._covering_refusal(tools, *a)

    ok, response, status = OrdersToolkit._square_off(tools, LONG, "NFO", "MIS")

    assert (ok, status, sent) == (False, 409, [])
    assert "covers a short" in response["message"]


def test_a_live_close_all_does_not_send_again_what_scalping_just_sent(broker):
    broker.positions = {LONG: 65}
    reduce_only.note_scalping_close_all("zerodha", (LONG, "NFO", "MIS"), "SELL", 65, "", 65)

    ok, response, _status = _close_all()

    assert not ok and broker.sent == []
    assert f"{LONG}: not sent again" in response["message"]
