"""Trade D751: a Scalping stop on a long option does not sell it while it covers a held short."""

import pytest
from scalping_desk import EXPIRY, LEG, fall_on

pytest_plugins = ["scalping_desk"]

SHORT = {**LEG, "symbol": f"NIFTY{EXPIRY}25900CE", "quantity": "-75"}


def _with_short(desk, exchange, held: dict) -> None:
    read = exchange.positionbook

    def book():
        exchange.position_answer = None
        ok, body, code = read()
        exchange.position_answer = book
        return ok, {**body, "data": [*body["data"], *([SHORT] if held["short"] else [])]}, code

    exchange.position_answer = book


def test_the_stop_keeps_a_covering_long_and_says_so_once(desk) -> None:
    exchange = desk.open(75, [])
    held = {"short": True}
    _with_short(desk, exchange, held)

    fall_on(desk, 40)

    assert exchange.asked == []
    assert desk.stop_is_on()
    (message,) = [text for _status, text in desk.notices]
    assert "covers a short CE" in message and "Buy the short back first" in message

    held["short"] = False
    fall_on(desk, 80)
    assert [quantity for quantity, _when in exchange.asked] == [75]


def test_an_unreadable_short_row_does_not_hold_the_stop(desk) -> None:
    """A stop keeps what it did before when the book cannot say (D723 is the owner's to decide)."""
    exchange = desk.open(75, [])
    _with_short(desk, exchange, {"short": False})
    read = exchange.position_answer

    def book():
        ok, body, code = read()
        return ok, {**body, "data": [*body["data"], {**SHORT, "quantity": "?"}]}, code

    exchange.position_answer = book

    fall_on(desk, 20)

    assert [quantity for quantity, _when in exchange.asked] == [75]


@pytest.mark.parametrize("first", ["live close all", "scalping close all"])
def test_scalping_close_all_and_live_close_all_share_what_was_sent(
    desk, monkeypatch, first
) -> None:
    import blueprints.scalping as scalping
    import services.reduce_only_service as reduce_only
    from database import scalping_db

    reduce_only.reset_recent()
    monkeypatch.setattr(
        scalping, "_resolve_session_auth", lambda: (None, "zerodha", "key", None, 200)
    )
    exchange = desk.open(75, [])
    exchange.position_lag = 60.0
    scalping_db.track_symbol(**LEG, mode="live")
    key = (LEG["symbol"], "NFO", "NRML", "SELL")
    guard = reduce_only.CloseAllGuard("zerodha", "key", None, False)
    monkeypatch.setattr(reduce_only, "_orders", lambda *_: [])
    try:
        if first == "scalping close all":
            body, code = desk.press(scalping.close_all, seconds=1)
            assert code == 200, body
            assert guard.outstanding(key, 75, "scalping_close_all:zerodha")[0] == 75
        else:
            order = {
                "symbol": key[0],
                "exchange": "NFO",
                "product": "NRML",
                "action": "SELL",
                "quantity": 75,
            }
            reduce_only.note_sent("close_all:zerodha", [order], {}, {key: (75, frozenset())}, False)
            body, code = desk.press(scalping.close_all, seconds=1)
            assert exchange.asked == [] and code == 502, body
            assert "not sent again" in body["message"]
    finally:
        reduce_only.reset_recent()
