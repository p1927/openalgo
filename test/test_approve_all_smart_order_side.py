"""A queued smart order trades toward its target position, so Approve All must take its side from
that, not from ``action`` (Trade D714, D854): a "BUY" that sells is a sell."""

import json
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (the app's import order; a service imported first hits a cycle)
import services.pending_order_hedge as hedge
import services.reduce_only_service as reduce_only

SYMBOL = "NIFTY30DEC3024500CE"


def _sides(monkeypatch, held, target, action="BUY", status="pending", positions=None):
    monkeypatch.setattr(hedge, "_venue", lambda data, user: ("k", "t", "b", False))
    rows = [{"symbol": SYMBOL, "exchange": "NFO", "product": "NRML", "quantity": held}]
    monkeypatch.setattr(reduce_only, "_positions", positions or (lambda *venue: rows))
    data = {"symbol": SYMBOL, "exchange": "NFO", "product": "NRML", "action": action,
            "quantity": "75", "position_size": str(target)}
    row = SimpleNamespace(id=1, user_id="u", api_type="smartorder", status=status,
                          order_data=json.dumps(data))
    return {leg["action"] for leg in hedge.derivative_legs(row)[1]}


@pytest.mark.parametrize("held,target", [(75, 0), (150, 75), (0, -75), (-75, -150)])
def test_a_buy_that_would_sell_is_a_sell(monkeypatch, held, target):
    assert _sides(monkeypatch, held, target) == {"SELL"}


@pytest.mark.parametrize("held,target", [(-75, 0), (0, 0), (0, 75), (-150, -75), (75, 75)])
def test_a_buy_that_does_not_sell_stays_a_buy(monkeypatch, held, target):
    assert _sides(monkeypatch, held, target) == {"BUY"}


def test_a_sell_is_never_relabelled_a_buy(monkeypatch):
    assert _sides(monkeypatch, -75, 0, action="SELL") == {"SELL"}


def test_unreadable_positions_read_as_a_sell(monkeypatch):
    def unread(*venue):
        raise RuntimeError("no book")

    assert _sides(monkeypatch, 0, 75, positions=unread) == {"SELL"}


def test_a_sent_row_keeps_its_own_side(monkeypatch):
    assert _sides(monkeypatch, 150, 0, status="approved") == {"BUY"}
