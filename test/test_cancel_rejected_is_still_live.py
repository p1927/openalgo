"""A refused cancel or modify leaves the order working: it must never read as a finished order,
or the reduce-only check stops counting an exit that is still at the exchange."""

import pytest

from broker.fivepaisa.mapping.order_data import normalize_order_status
from broker.hdfcsecurities.mapping.order_data import map_order_status as hdfcsecurities
from broker.hdfcsky.mapping.order_data import map_order_status as hdfcsky
from broker.pocketful.mapping.order_data import calculate_order_statistics, transform_order_data


@pytest.mark.parametrize(
    "status",
    ["CANCEL_REJECTED", "MODIFY_REJECTED", "Cancel Rejected", "Modify Rejected"],
)
def test_a_rejected_cancel_or_modify_is_still_open(status):
    assert hdfcsecurities(status) == "open"
    assert hdfcsky(status.upper().replace(" ", "_")) == "open"
    assert normalize_order_status(status) == "open"
    assert transform_order_data([{"order_status": status}])[0]["order_status"] == "open"
    statistics = calculate_order_statistics([{"order_status": status, "order_side": "SELL"}])
    assert (statistics["total_open_orders"], statistics["total_rejected_orders"]) == (1, 0)


@pytest.mark.parametrize("status", ["Cancel Pending", "CANCEL_REQUESTED"])
def test_a_cancel_only_asked_for_is_still_open(status):
    assert normalize_order_status(status) == "open"
    assert transform_order_data([{"order_status": status}])[0]["order_status"] == "open"
    statistics = calculate_order_statistics([{"order_status": status, "order_side": "SELL"}])
    assert (statistics["total_open_orders"], statistics["total_cancelled_orders"]) == (1, 0)


def test_a_rejected_order_is_still_rejected():
    assert hdfcsecurities("REJECTED") == hdfcsky("BRACKET_ORDER_REJECTED") == "rejected"
    assert normalize_order_status("Rejected By Exch") == "rejected"
    assert transform_order_data([{"order_status": "REJECTED"}])[0]["order_status"] == "rejected"
