"""A live Close All and a single exit of one position never send it at the same moment (extends Trade D859).

Close All never waits for the other: the leg is left, and named. The single exit is refused at once, as
against another single exit."""

from types import SimpleNamespace

from services.close_position_service import exit_claim
from services.reduce_only_service import CloseAllGuard, reset_recent

ORDER = {"symbol": "INFY", "exchange": "NSE", "product": "MIS", "action": "SELL", "quantity": "10"}
LEG = ("zerodha", "INFY", "NSE", "MIS")


def _send(place):
    reset_recent()
    guard = CloseAllGuard("zerodha", "key", "token", False)
    answer, order, place = guard.claim(place, dict(ORDER))
    assert answer is None
    return guard, place(order, "token")


def test_a_leg_a_single_exit_is_sending_is_left_and_named():
    sent = []
    with exit_claim(*LEG) as is_ours:
        assert is_ours
        guard, (res, response, orderid) = _send(lambda data, auth: sent.append(data))

    assert sent == [] and orderid is None and res.status == 409
    assert "INFY" in response["message"] and guard.held_back


def test_a_single_exit_is_refused_only_while_close_all_sends_that_leg():
    during = []

    def place(data, auth):
        with exit_claim(*LEG) as is_ours:
            during.append(is_ours)
        return SimpleNamespace(status=200), {"status": "success"}, "1"

    _send(place)

    assert during == [False]
    with exit_claim(*LEG) as is_ours:
        assert is_ours
    reset_recent()
