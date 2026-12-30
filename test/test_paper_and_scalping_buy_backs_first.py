"""Paper Close All, the MIS square-off and Scalping's Close All buy shorts back first (Trade D714).

A long that covers a short whose buy-back was refused or has not filled stays (D743); every other position is
still sent, whatever becomes of the one before it.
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
from database.sandbox_db import SandboxPositions
from services import scalping_exit
from services.scalping_exit import ExitAnswer
from utils.order_outcome import OrderOutcome, Outcome

pytest_plugins = ["scalping_desk"]

LONG, SHORT = "NIFTY30DEC2626100CE", "NIFTY30DEC2626000CE"
OTHER = "NIFTY30DEC2625000PE"  # a long that covers nothing here


class Positions:
    """A paper book that lists the hedge before the short. ``buy_back``: refused, rests or filled."""

    sent: list[str] = []
    buy_back = "refused"

    def __init__(self, _user_id):
        pass

    def get_open_positions(self):
        rows = [
            {"symbol": s, "exchange": "NFO", "product": "MIS", "quantity": q}
            for s, q in ((LONG, 65), (SHORT, -65), (OTHER, 65))
        ]
        return True, {"data": rows}, 200

    def close_position(self, symbol, exchange, product):
        self.sent.append(symbol)
        ok = symbol != SHORT or self.buy_back != "refused"
        return ok, {"message": "refused"}, 200 if ok else 400

    def short_covered_by(self, symbol, exchange, product=None):
        return symbol == LONG and not (SHORT in self.sent and self.buy_back == "filled")


@pytest.fixture(autouse=True)
def _fresh_book():
    Positions.sent = []
    Positions.buy_back = "refused"


BUY_BACKS = [("refused", [SHORT, OTHER]), ("rests", [SHORT, OTHER]), ("filled", [SHORT, LONG, OTHER])]


@pytest.mark.parametrize(("buy_back", "sent"), BUY_BACKS)
def test_paper_close_all_keeps_the_hedge_until_the_short_is_bought_back(monkeypatch, buy_back, sent):
    Positions.buy_back = buy_back
    monkeypatch.setattr(sandbox_service, "PositionManager", Positions)
    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda _key: "trader")

    ok, response, _ = sandbox_service.sandbox_close_position({}, "key", {})

    assert Positions.sent == sent
    failures = {"refused": 2, "rests": 1, "filled": 0}[buy_back]
    assert (ok, response["failed_closures"]) == (not failures, failures)
    assert ("not sold" in response["message"]) is (buy_back != "filled")


def test_paper_close_all_counts_no_failure_for_a_flat_row_of_a_held_hedge(monkeypatch):
    class WithFlatRow(Positions):
        def get_open_positions(self):
            _ok, body, status = super().get_open_positions()
            body["data"].append({"symbol": LONG, "exchange": "NFO", "product": "NRML", "quantity": 0})
            return True, body, status

    monkeypatch.setattr(sandbox_service, "PositionManager", WithFlatRow)
    monkeypatch.setattr(sandbox_service, "get_user_id_from_apikey", lambda _key: "trader")

    _ok, response, _ = sandbox_service.sandbox_close_position({}, "key", {})

    assert response["failed_closures"] == 2  # the refused short and its hedge, once each


@pytest.mark.parametrize(("buy_back", "sent"), BUY_BACKS)
def test_mis_square_off_keeps_the_hedge_until_the_short_is_bought_back(monkeypatch, buy_back, sent):
    Positions.buy_back = buy_back
    monkeypatch.setattr(squareoff, "PositionManager", Positions)
    rows = [
        SimpleNamespace(id=i, user_id="trader", symbol=s, exchange="NFO", product="MIS", quantity=q)
        for i, (s, q) in enumerate(((LONG, 65), (SHORT, -65), (OTHER, 65)))
    ]

    failed = squareoff.SquareOffManager._square_off_positions(None, rows)

    assert Positions.sent == sent
    assert failed == {"refused": {0, 1}, "rests": {0}, "filled": set()}[buy_back]


@pytest.mark.parametrize(("short_left", "held"), [(-65, True), (0, False)])
def test_paper_book_names_the_short_a_long_covers(short_left, held):
    from sandbox.position_manager import PositionManager

    session = SandboxPositions.query.session
    SandboxPositions.metadata.create_all(session.get_bind())
    for symbol, quantity in ((LONG, 65), (SHORT, short_left), (OTHER, -65)):
        session.add(SandboxPositions(
            user_id="hedge-test", symbol=symbol, exchange="NFO", product="MIS",
            quantity=quantity, average_price=1,
        ))
    try:
        session.flush()
        book = PositionManager("hedge-test")
        assert book.short_covered_by(LONG, "NFO") is held
        assert book.short_covered_by(LONG, "NFO", "NRML") is False
        assert book.short_covered_by("SBIN", "NSE") is False
    finally:
        session.rollback()


@pytest.mark.parametrize(("buy_back", "sent"), BUY_BACKS)
def test_scalping_close_all_keeps_the_hedge_until_the_short_is_bought_back(desk, monkeypatch, buy_back, sent):
    legs = [{"symbol": s, "exchange": "NFO", "product": "NRML"} for s in (LONG, SHORT, OTHER)]
    rows = [{**leg, "quantity": q} for leg, q in zip(legs, ("75", "-75", "75"), strict=True)]
    orders: list[tuple[str, str]] = []

    def send(leg, action, quantity, *_rest):
        orders.append((leg.symbol, action))
        refused = leg.symbol == SHORT and buy_back == "refused"
        if leg.symbol == SHORT and buy_back == "filled":
            rows[1]["quantity"] = "0"
        outcome = Outcome.REFUSED if refused else Outcome.ACCEPTED
        answer = {"status": "error" if refused else "success", "message": "refused"}
        return ExitAnswer((OrderOutcome(quantity, outcome),), answer, 400 if refused else 200)

    monkeypatch.setattr(monitor_module, "send_exit", send)
    monkeypatch.setattr(scalping_exit, "read_positions", lambda _auth: (rows, ""))
    monkeypatch.setattr(scalping, "FILL_WAITS_S", (0.0, 0.0))
    for leg in legs:
        scalping_db.track_symbol(**leg, mode="live")

    body, code = desk.press(scalping.close_all)

    assert [symbol for symbol, _ in orders] == sent, body
    assert (code == 200) is (buy_back == "filled"), body
    if buy_back != "filled":
        assert f"{LONG}: not sold" in body["message"]
