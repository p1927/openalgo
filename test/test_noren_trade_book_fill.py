"""A Noren trade-book row is one fill: flqty/flprc, not the order's qty/avgprc (#2464)."""

import importlib

import pytest


@pytest.mark.parametrize("broker", ["flattrade", "shoonya", "zebu", "tradesmart"])
def test_two_fills_of_one_order_count_its_quantity_once(broker):
    mapping = importlib.import_module(f"broker.{broker}.mapping.order_data")
    rows = [
        {"norenordno": "1", "qty": "120", "avgprc": "10", "flqty": "50", "flprc": "9"},
        {"norenordno": "1", "qty": "120", "avgprc": "10", "flqty": "70", "flprc": "11"},
    ]
    trades = mapping.transform_tradebook_data(rows)
    assert [int(t["quantity"]) for t in trades] == [50, 70]
    assert [float(t["average_price"]) for t in trades] == [9, 11]
    assert [float(t["trade_value"]) for t in trades] == [450, 770]


@pytest.mark.parametrize("broker", ["flattrade", "shoonya", "zebu", "tradesmart"])
def test_a_row_with_no_fill_fields_keeps_the_order_ones(broker):
    mapping = importlib.import_module(f"broker.{broker}.mapping.order_data")
    [trade] = mapping.transform_tradebook_data([{"qty": "120", "avgprc": "10"}])
    assert (int(trade["quantity"]), float(trade["average_price"])) == (120, 10)
