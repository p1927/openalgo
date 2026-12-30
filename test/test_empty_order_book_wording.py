"""An empty order book worded about orders is empty; the same words never make a position read flat."""

import pytest

from utils.position_read import says_no_positions


@pytest.mark.parametrize("message", ["No orders found", "No Order Found", "No trades", "No data found"])
def test_order_book_wording_reads_empty(message):
    assert says_no_positions({"statusMessage": message}, ("statusMessage",), orders=True)


@pytest.mark.parametrize("message", ["No orders found", "Session expired", "no order permission"])
def test_position_reads_and_refusals_stay_failed(message):
    assert not says_no_positions({"statusMessage": message}, ("statusMessage",))
    if message != "No orders found":
        assert not says_no_positions({"statusMessage": message}, ("statusMessage",), orders=True)
