"""Scalping's closes and stops share the one exit claim of a position (Trade D859).

While Positions Exit, a smart close, Flow or a live Close All sends a position, Scalping sends
nothing for it: a stop stays on, tries again and tells the trader, and a Close is refused. While
Scalping sends it, those are refused. Scalping's own stop and Close do not refuse each other.
"""

from __future__ import annotations

import pytest
from scalping_desk import LEG, SYMBOL, once

import blueprints.scalping as scalping
from services.close_position_service import exit_claim

pytest_plugins = ["scalping_desk"]

POSITION = ("zerodha", SYMBOL, "NFO", "NRML")


@pytest.fixture(autouse=True)
def _account(monkeypatch) -> None:
    monkeypatch.setattr(
        "database.auth_db.get_auth_token_broker", lambda *_a, **_k: ("token", "zerodha")
    )


def is_free() -> bool:
    with exit_claim(*POSITION) as is_ours:
        return is_ours


def test_a_stop_waits_out_another_exit_and_then_fires(desk) -> None:
    exchange = desk.open(75, [])
    with exit_claim(*POSITION) as is_ours:
        assert is_ours
        desk.breach(10)
        assert exchange.asked == []
        assert desk.stop_is_on()

    desk.breach(10)

    assert [quantity for quantity, _when in exchange.asked] == [75]
    assert exchange.left() == 0
    assert not desk.stop_is_on()
    assert is_free()


def test_the_trader_hears_of_a_stop_that_is_held_back_for_long(desk) -> None:
    desk.open(75, [])
    with exit_claim(*POSITION):
        desk.breach(120)

    assert len(desk.errors) == 1
    assert "Another exit" in desk.errors[0]
    assert desk.stop_is_on()


@pytest.mark.parametrize("close", ["close_row", "close_all"])
def test_a_close_beside_another_exit_sends_nothing(desk, close) -> None:
    exchange = desk.open(75, [])
    with exit_claim(*POSITION):
        body, code = desk.close_row(75) if close == "close_row" else desk.close_all()

    assert exchange.asked == []
    assert code >= 400 and "already being sent" in body["message"]
    assert desk.stop_is_on()


@pytest.mark.parametrize("sender", ["stop", "close_row"])
def test_another_exit_is_refused_while_scalping_sends(desk, sender) -> None:
    exchange = desk.open(75, [])
    during: list[bool] = []
    once(desk, lambda: exchange.is_busy, lambda: during.append(is_free()))

    desk.breach(5) if sender == "stop" else desk.close_row(75)

    assert during == [False]
    assert exchange.left() == 0
    assert is_free()


def test_scalpings_own_close_is_not_refused_beside_its_stop(desk) -> None:
    exchange = desk.open(3600, [])
    answers: list[tuple] = []
    once(
        desk,
        lambda: exchange.is_busy,
        lambda: answers.append(
            desk.request(
                scalping.close_leg,
                {**LEG, "action": "SELL", "quantity": 3600},
            )
        ),
    )

    desk.breach(30)

    [(body, _code)] = answers
    assert "already being sent" not in body.get("message", "")
    assert exchange.left() == 0
    assert is_free()
