"""Two orders on one paper position, or two writers on one order, met together."""

from test_depth_part_fill import (  # noqa: F401
    _assert_margin_consistent,
    _place,
    _position,
    _tick,
    market,
)


def test_a_second_resting_cnc_sell_of_the_same_shares_is_refused_at_the_fill(market):
    _place(quantity=10, product="CNC")
    target = _place("SELL", "LIMIT", 10, product="CNC", price=105.0)
    stop = _place("SELL", "SL-M", 10, product="CNC", trigger_price=95.0)

    assert _tick(target, ltp=106.0, bid=106.0).order_status == "complete"
    stop = _tick(stop, ltp=94.0, bid=94.0)

    assert stop.order_status == "rejected" and "Cannot sell" in stop.rejection_reason
    assert _position().quantity == 0
    _assert_margin_consistent()
