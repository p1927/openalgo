"""A basket's shorts wait for its buys, and are not sent when a derivative buy is not accepted."""

from services.basket_order_service import _hedge_not_accepted

BUY = {"symbol": "NIFTY30DEC3024000CE", "exchange": "NFO", "action": "BUY"}


def test_a_refused_or_unanswered_derivative_buy_holds_the_sells():
    assert _hedge_not_accepted([BUY], [{"symbol": BUY["symbol"], "status": "error"}])
    assert _hedge_not_accepted([BUY], [])
    assert not _hedge_not_accepted([BUY], [{"symbol": BUY["symbol"], "status": "success", "orderid": "1"}])


def test_an_equity_buy_holds_nothing():
    assert not _hedge_not_accepted([{"symbol": "SBIN", "exchange": "NSE"}], [])
