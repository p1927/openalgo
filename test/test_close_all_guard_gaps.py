"""Trade D746: Scalping's Close All shares live Close All's one-at-a-time guard, and both it and paper keep a
long that covers any short of the account: untracked, under another product, or of an unreadable size."""

from typing import Any

import pytest

import restx_api  # noqa: F401  loads the services in the order the app does

# isort: split

import blueprints.scalping as scalping
import services.close_position_service as closing
import services.scalping_risk_monitor_service as monitor_module
from database import scalping_db
from database.sandbox_db import SandboxPositions
from services import scalping_exit
from services.scalping_exit import ExitAnswer
from utils.order_outcome import OrderOutcome, Outcome

pytest_plugins = ["scalping_desk"]

LONG, SHORT = "NIFTY30DEC2626100CE", "NIFTY30DEC2626000CE"


def _account(monkeypatch, tracked: dict, untracked: dict | None = None, during=lambda: None):
    """Scalping's Close All over these positions; returns what it sends."""
    rows = [
        {"symbol": s, "exchange": "NFO", "product": "NRML", "quantity": q}
        for s, q in {**tracked, **(untracked or {})}.items()
    ]
    sent: list[str] = []

    def send(leg, action, quantity, *_rest):
        during()
        sent.append(leg.symbol)
        outcome = OrderOutcome(quantity, Outcome.ACCEPTED)
        return ExitAnswer((outcome,), {"status": "success"}, 200)

    monkeypatch.setattr(monitor_module, "send_exit", send)
    monkeypatch.setattr(scalping_exit, "read_positions", lambda _auth: (rows, ""))
    monkeypatch.setattr(scalping, "FILL_WAITS_S", (0.0,))
    for symbol in tracked:
        scalping_db.track_symbol(symbol=symbol, exchange="NFO", product="NRML", mode="live")
    return sent


def test_live_close_all_sends_nothing_while_scalping_close_all_is_under_way(desk, monkeypatch):
    live: list = []

    class Plugin:
        def close_all_positions(self, _key, _auth):
            live.append("sent")
            return {"status": "success"}, 200

    monkeypatch.setattr(closing, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(closing, "import_broker_module", lambda _name: Plugin())
    monkeypatch.setattr(closing, "add_leftover_stops", lambda *a, **k: None)
    answers = []

    def press_live():
        answers.append(closing.close_position_with_auth({}, "token", "zerodha", {"apikey": "k"}))

    sent = _account(monkeypatch, {LONG: "75"}, during=press_live)
    monkeypatch.setattr(
        scalping, "_resolve_session_auth", lambda: (None, "zerodha", "key", None, 200)
    )

    body, code = desk.press(scalping.close_all)

    assert (code, sent, live) == (200, [LONG], []), body
    ((ok, response, status),) = answers
    assert (ok, status) == (False, 409) and "already under way" in response["message"]


def test_scalping_close_all_sends_nothing_while_live_close_all_is_under_way(desk, monkeypatch):
    sent = _account(monkeypatch, {LONG: "75"})
    monkeypatch.setattr(
        scalping, "_resolve_session_auth", lambda: (None, "zerodha", "key", None, 200)
    )
    held = closing.claim_close_all("zerodha")
    assert held is not None
    try:
        body, code = desk.press(scalping.close_all)
    finally:
        held.release()

    assert (code, sent) == (409, []), body


@pytest.mark.parametrize(
    ("tracked", "untracked"),
    [
        ({LONG: "75"}, {SHORT: "-75"}),
        ({LONG: "75", SHORT: "?"}, {}),
        ({LONG: "75"}, {SHORT: None}),
    ],
    ids=["untracked short", "unreadable tracked short", "unreadable untracked short"],
)
def test_scalping_close_all_keeps_a_long_over_any_short_of_the_account(
    desk, monkeypatch, tracked, untracked
):
    sent = _account(monkeypatch, tracked, untracked)

    body, code = desk.press(scalping.close_all)

    assert (code, sent) == (502, []), body
    assert f"{LONG}: not sold" in body["message"]


@pytest.mark.parametrize(
    ("rows", "symbol", "product", "held"),
    [
        ([(LONG, "MIS", 65), (SHORT, "NRML", -65)], LONG, "MIS", True),
        ([(LONG, "MIS", 65), (LONG, "NRML", -65)], LONG, "MIS", True),
        ([(LONG, "MIS", 65), (LONG, "NRML", -65)], LONG, "NRML", False),  # the buy-back itself
    ],
    ids=["short under another product", "same symbol short under another", "never a buy-back"],
)
def test_paper_counts_shorts_across_products(rows, symbol, product, held):
    from sandbox.position_manager import PositionManager

    session = SandboxPositions.query.session
    SandboxPositions.metadata.create_all(session.get_bind())
    for name, held_as, quantity in rows:
        session.add(
            SandboxPositions(
                user_id="gap-test",
                symbol=name,
                exchange="NFO",
                product=held_as,
                quantity=quantity,
                average_price=1,
            )
        )
    try:
        session.flush()
        assert PositionManager("gap-test").short_covered_by(symbol, "NFO", product) is held
    finally:
        session.rollback()


def test_the_mis_square_off_keeps_a_long_over_an_nrml_short(monkeypatch):
    from types import SimpleNamespace

    import sandbox.squareoff_manager as squareoff

    session = SandboxPositions.query.session
    SandboxPositions.metadata.create_all(session.get_bind())
    for symbol, product, quantity in ((LONG, "MIS", 65), (SHORT, "NRML", -65)):
        session.add(
            SandboxPositions(
                user_id="gap-test",
                symbol=symbol,
                exchange="NFO",
                product=product,
                quantity=quantity,
                average_price=1,
            )
        )
    sent: list[str] = []

    def close(_self, symbol, *_args):
        sent.append(symbol)
        return True, {}, 200

    monkeypatch.setattr(squareoff.PositionManager, "close_position", close)
    try:
        session.flush()
        long = SandboxPositions.query.filter_by(user_id="gap-test", symbol=LONG).one()
        position = SimpleNamespace(
            id=long.id, user_id="gap-test", symbol=LONG, exchange="NFO", product="MIS", quantity=65
        )
        manager: Any = SimpleNamespace()
        failed = squareoff.SquareOffManager._square_off_positions(manager, [position])
        assert (sent, failed) == ([], {long.id})
    finally:
        session.rollback()
