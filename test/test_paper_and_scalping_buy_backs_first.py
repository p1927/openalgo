"""Paper Close All, the MIS square-off and Scalping's Close All buy shorts back first (Trade D714).

They only reorder: every position is still sent, whatever becomes of the one before it.
"""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  loads the services in the order the app does

# isort: split

import blueprints.scalping as scalping
import sandbox.squareoff_manager as squareoff
import services.sandbox_service as sandbox_service
import services.scalping_risk_monitor_service as monitor_module
from database import scalping_db
from services import scalping_exit
from services.scalping_exit import ExitAnswer
from utils.order_outcome import OrderOutcome, Outcome

pytest_plugins = ["scalping_desk"]

LONG, SHORT = "NIFTY30DEC2626100CE", "NIFTY30DEC2626000CE"


class Positions:
    """A paper book that lists the hedge before the short, and takes no buy-back."""

    sent: list[str] = []

    def __init__(self, _user_id):
        pass

    def get_open_positions(self):
        rows = [
            {"symbol": s, "exchange": "NFO", "product": "MIS", "quantity": q}
            for s, q in ((LONG, 65), (SHORT, -65))
        ]
        return True, {"data": rows}, 200

    def close_position(self, symbol, exchange, product):
        self.sent.append(symbol)
        return symbol == LONG, {"message": "refused"}, 200 if symbol == LONG else 400


@pytest.fixture(autouse=True)
def _fresh_book():
    Positions.sent = []


def test_paper_close_all_buys_back_first_and_still_sends_every_exit(monkeypatch):
    monkeypatch.setattr(sandbox_service, "PositionManager", Positions)
    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda _key: "trader")

    ok, response, _ = sandbox_service.sandbox_close_position({}, "key", {})

    assert Positions.sent == [SHORT, LONG]
    assert (ok, response["closed_positions"], response["failed_closures"]) == (False, 1, 1)


def test_mis_square_off_buys_back_first(monkeypatch):
    monkeypatch.setattr(squareoff, "PositionManager", Positions)
    rows = [
        SimpleNamespace(id=i, user_id="trader", symbol=s, exchange="NFO", product="MIS", quantity=q)
        for i, (s, q) in enumerate(((LONG, 65), (SHORT, -65)))
    ]

    failed = squareoff.SquareOffManager._square_off_positions(None, rows)

    assert Positions.sent == [SHORT, LONG]
    assert failed == {1}


def test_scalping_close_all_buys_back_first(desk, monkeypatch):
    legs = [{"symbol": s, "exchange": "NFO", "product": "NRML"} for s in (LONG, SHORT)]
    rows = [{**leg, "quantity": q} for leg, q in zip(legs, ("75", "-75"), strict=True)]
    sent: list[tuple[str, str]] = []

    def send(leg, action, quantity, *_rest):
        sent.append((leg.symbol, action))
        answer = {"status": "success"}
        return ExitAnswer((OrderOutcome(quantity, Outcome.ACCEPTED),), answer, 200)

    monkeypatch.setattr(monitor_module, "send_exit", send)
    monkeypatch.setattr(scalping_exit, "read_positions", lambda _auth: (rows, ""))
    for leg in legs:
        scalping_db.track_symbol(**leg, mode="live")

    body, code = desk.press(scalping.close_all)

    assert (body["status"], code) == ("success", 200), body
    assert sent == [(SHORT, "BUY"), (LONG, "SELL")]
