"""Fork (Trade D886): a far-off or wrong-side price on an order waiting for approval is said, never changed."""

from __future__ import annotations

import pytest

from services import order_price_check

QUOTE = {"ltp": 100.0, "bid": 99.5, "ask": 100.5}


def _warn(order, quote=QUOTE):
    return order_price_check.price_warning(order, lambda symbol, exchange: quote)


def _leg(**extra):
    return {"symbol": "SBIN", "exchange": "NSE", "action": "BUY", "pricetype": "LIMIT", **extra}


@pytest.mark.parametrize("order", [
    _leg(price=101), _leg(price=99), _leg(action="SELL", price=99.5),
    _leg(pricetype="SL", price=103, trigger_price=102), _leg(pricetype="MARKET", price=0),
])
def test_a_price_near_the_quote_says_nothing(order):
    assert _warn(order) is None


@pytest.mark.parametrize("order, said", [
    (_leg(price=150), "far above"),
    (_leg(price=50), "far below"),
    (_leg(action="SELL", price=50), "far below"),
    (_leg(pricetype="SL", price=99, trigger_price=98), "triggers at once"),
    (_leg(action="SELL", pricetype="SL-M", trigger_price=101), "triggers at once"),
    (_leg(pricetype="SL-M", trigger_price=130), "far from"),
    (_leg(pricetype="SL", price=101, trigger_price=102), "below its trigger"),
])
def test_a_far_off_or_wrong_side_price_is_said(order, said):
    warning = _warn(order)
    assert said in warning and "SBIN" in warning


@pytest.mark.parametrize("quote", [None, {}, {"ltp": 0}, {**QUOTE, "stale": True}, {"ltp": 100, "bid": 101, "ask": 99}])
def test_no_usable_quote_says_the_price_was_not_checked(quote):
    assert "not checked" in _warn(_leg(price=150), quote)


def test_every_leg_of_a_basket_is_checked():
    basket = {"orders": [_leg(price=100), _leg(symbol="ITC", price=500)]}
    assert "ITC" in _warn(basket) and "SBIN" not in _warn(basket)


def test_a_check_that_fails_never_stops_the_order():
    def broken(symbol, exchange):
        raise RuntimeError("vendor down")

    assert "not checked" in order_price_check.price_warning(_leg(price=150), broken)


def test_the_queued_reply_and_the_stored_order_carry_the_warning_beside_the_callers_own(monkeypatch):
    from services import order_router_service as router

    stored = {}
    monkeypatch.setattr(router, "verify_api_key", lambda key: "trader")
    monkeypatch.setattr(router, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(router, "create_pending_order", lambda user, kind, data: stored.update(data) or 7)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a, **k: None)
    monkeypatch.setattr(router, "_ping_approval", lambda *a, **k: None)
    monkeypatch.setattr(router, "warning_for_api_key", lambda order, key: "SBIN: far off.")

    ok, reply, _ = router.queue_order("key", _leg(price=150, warning="Charges are high."), "placeorder")

    assert ok and reply["warning"] == stored["warning"] == "Charges are high. SBIN: far off."
    assert stored["price"] == 150  # nothing about the order changes
