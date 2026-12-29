"""A refused or unconfirmed buy never lets the covering sell go out (basket, options multi-order,
close all), and a freeze-sliced exit is not a success on an unconfirmed first slice."""

from types import SimpleNamespace

import pytest

import broker.indmoney.api.order_api as oa
import restx_api  # noqa: F401  (the app's import order; a service imported first hits a cycle)
import services.basket_order_service as basket
import services.options_multiorder_service as multi
import services.place_order_service as single
import services.split_order_service as split
from utils import freeze_slices
from utils.freeze_slices import send_exit_slices

REFUSAL = {"status": "failure", "error": {"msg": "margin shortfall"}}
HTTP_200 = SimpleNamespace(status=200)
BUY = {"symbol": "NIFTY30DEC3024500CE", "exchange": "NFO", "action": "BUY", "quantity": "65"}
SELL = {"symbol": "NIFTY30DEC3024000CE", "exchange": "NFO", "action": "SELL", "quantity": "65"}


def _module(sent, reply):
    def place(order, auth):
        sent.append(order["action"])
        return HTTP_200, reply, None

    return SimpleNamespace(place_order_api=place)


@pytest.mark.parametrize("reply", [REFUSAL, {"error": "Invalid JSON response"}])
def test_basket_sell_waits_for_a_confirmed_buy(monkeypatch, reply):
    sent = []
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket, "import_broker_module", lambda name: _module(sent, reply))
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)

    _, answer, _ = basket.process_basket_order_with_auth(
        {"orders": [SELL, BUY], "strategy": "s", "apikey": "k"}, "token", "indmoney", {}
    )

    assert sent == ["BUY"]
    buy, sell = answer["results"]
    assert sell["message"] == basket._WITHHELD
    if reply is REFUSAL:
        assert buy["status"] == "error" and buy["message"] == "margin shortfall"
        assert "outcome_unknown" not in buy


def test_place_and_split_orders_report_a_200_refusal(monkeypatch):
    monkeypatch.setattr(single, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(single, "import_broker_module", lambda name: _module([], REFUSAL))
    monkeypatch.setattr(single.bus, "publish", lambda event: None)

    ok, answer, status = single.place_order_with_auth(dict(BUY), "token", "indmoney", {})
    row = split.place_single_order(dict(BUY), _module([], REFUSAL), "token", 1, 1)

    assert (ok, answer["message"], status) == (False, "margin shortfall", 400)
    assert row["status"] == "error" and "outcome_unknown" not in row


@pytest.mark.parametrize(
    "buy_result",
    [
        {"status": "error", "exchange": "NFO"},
        {"status": "success", "exchange": "NFO", "orderid": None, "outcome_unknown": True},
        {
            "status": "success",
            "exchange": "NFO",
            "split_results": [{"status": "success", "orderid": "1"}, {"status": "error"}],
        },
    ],
)
def test_options_multiorder_withholds_the_sell(monkeypatch, buy_result):
    sent = []

    def place(leg, common, api_key, index, *args, **kwargs):
        sent.append(leg["action"])
        return {**buy_result, "leg": index + 1}

    monkeypatch.setattr(multi, "resolve_and_place_leg", place)
    monkeypatch.setattr(multi, "get_underlying_ltp", lambda *a: (True, 24000.0, ""))
    monkeypatch.setattr(multi, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(multi.bus, "publish", lambda event: None)
    legs = [{"action": "SELL"}, {"action": "BUY"}]

    _, answer, _ = multi.process_multiorder_with_auth(
        {"underlying": "NIFTY", "exchange": "NSE_INDEX", "legs": legs}, "t", "indmoney", "k", {}
    )

    assert sent == ["BUY"]
    assert answer["results"][0]["message"] == basket._WITHHELD


@pytest.mark.parametrize("buy_back_accepted", [True, False])
def test_close_all_buys_back_first_and_keeps_the_hedge(monkeypatch, buy_back_accepted):
    sent = []
    rows = [{"security_id": "LONG", "net_qty": 65}, {"security_id": "SHORT", "net_qty": -65}]

    def place(order, auth):
        sent.append(order["symbol"])
        if order["action"] == "BUY" and not buy_back_accepted:
            return HTTP_200, REFUSAL, None
        return HTTP_200, {"status": "success", "orderid": "1"}, "1"

    monkeypatch.setattr(oa, "get_positions", lambda *a, **k: rows)
    monkeypatch.setattr(oa, "_position_exchange", lambda position: "NFO")
    monkeypatch.setattr(oa, "get_symbol", lambda token, exchange: token)
    monkeypatch.setattr(oa, "place_order_api", place)
    monkeypatch.setattr(freeze_slices, "get_freeze_qty_for_option", lambda symbol, exchange: 0)

    answer, status = oa.close_all_positions("key", "token")

    if buy_back_accepted:
        assert sent == ["SHORT", "LONG"] and status == 200
    else:
        assert sent == ["SHORT"] and status == 500
        assert "LONG: not sold" in answer["message"]


def test_an_unconfirmed_first_slice_is_not_a_placed_exit():
    sent = []

    def place(order, auth):
        sent.append(order["quantity"])
        return HTTP_200, {"status": "success", "orderid": None}, None

    res, report, orderid = send_exit_slices(place, {"symbol": "X"}, "t", [1755, 1755, 390])

    assert sent == ["1755"] and res.status == 502 and orderid is None
    assert report["status"] == "error" and report["closed_quantity"] == 0
    assert "may have been placed" in report["message"] and "2145 not sent" in report["message"]
