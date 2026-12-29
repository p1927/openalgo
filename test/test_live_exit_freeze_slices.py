"""A live exit above the exchange freeze quantity goes in slices; nothing is ever sent twice (Trade D671)."""

import types

import pytest

from broker.indmoney.api import order_api
from services import place_smart_order_service
from utils import freeze_slices

SYMBOL = "NIFTY30DEC2624000CE"
EXIT = {"symbol": SYMBOL, "exchange": "NFO", "product": "NRML", "action": "BUY", "quantity": "0",
        "position_size": "0"}


def _broker(monkeypatch, held, answers=()):
    """IndMoney with an in-memory broker: `answers` says what each order request gets ("ok" once used up)."""
    sent = []
    answers = list(answers)

    def place(data, auth):
        answer = answers.pop(0) if answers else "ok"
        sent.append((data["action"], int(data["quantity"])))
        if answer == "lost":
            raise TimeoutError("read timed out")
        if answer == "refused":
            return types.SimpleNamespace(status=200), {"status": "failure", "error": {"msg": "no margin"}}, None
        orderid = f"o{len(sent)}"
        return types.SimpleNamespace(status=200), {"status": "success", "orderid": orderid}, orderid

    monkeypatch.setattr(order_api, "place_order_api", place)
    monkeypatch.setattr(order_api, "get_open_position", lambda *a: str(held))
    monkeypatch.setattr(freeze_slices, "get_freeze_qty_for_option", lambda symbol, exchange: 1800)
    monkeypatch.setattr(freeze_slices, "_lot_size", lambda symbol, exchange: 65)
    return sent


@pytest.mark.parametrize("held,action", [(3900, "SELL"), (-3900, "BUY")])
def test_an_exit_above_the_freeze_goes_in_whole_lot_slices(monkeypatch, held, action):
    sent = _broker(monkeypatch, held)

    res, response, orderid = order_api.place_smartorder_api(dict(EXIT), "auth")

    assert res.status == 200 and orderid == "o1"
    assert sent == [(action, 1755), (action, 1755), (action, 390)]
    assert response["orderids"] == ["o1", "o2", "o3"]


@pytest.mark.parametrize("held,target", [(0, 2600), (65, 2600), (1950, -1950)])
def test_an_entry_or_reversal_is_not_sliced(monkeypatch, held, target):
    sent = _broker(monkeypatch, held)

    order_api.place_smartorder_api({**EXIT, "position_size": str(target)}, "auth")

    assert [q for _, q in sent] == [abs(target - held)]


@pytest.mark.parametrize("answer,words", [("refused", "was refused: no margin"), ("lost", "may have been placed")])
def test_a_failed_slice_stops_the_exit_and_says_what_went(monkeypatch, answer, words):
    sent = _broker(monkeypatch, 3900, ["ok", answer])

    res, response, orderid = order_api.place_smartorder_api(dict(EXIT), "auth")

    assert len(sent) == 2, "nothing more is sent, and nothing is sent again"
    assert res.status != 200 and orderid is None and response["status"] == "error"
    assert response["closed_quantity"] == 1755 and response["orderids"] == ["o1"]
    for part in ("1755 of 3900", "o1", words, "390 not sent", "Check the order book"):
        assert part in response["message"]


def test_the_smart_order_service_passes_the_partial_report_on(monkeypatch):
    _broker(monkeypatch, 3900, ["ok", "refused"])
    monkeypatch.setattr(place_smart_order_service, "get_analyze_mode", lambda: False)

    success, response, status = place_smart_order_service.place_smart_order(
        {**EXIT, "pricetype": "MARKET", "strategy": "t", "apikey": "key"}, auth_token="auth", broker="indmoney")

    assert not success and status == 502 and "1755 of 3900" in response["message"]
    assert response["closed_quantity"] == 1755 and response["orderids"] == ["o1"]


def test_a_refusal_the_broker_answers_with_200_is_not_a_success(monkeypatch):
    _broker(monkeypatch, 650, ["refused"])
    monkeypatch.setattr(place_smart_order_service, "get_analyze_mode", lambda: False)

    success, response, status = place_smart_order_service.place_smart_order(
        {**EXIT, "pricetype": "MARKET", "strategy": "t", "apikey": "key"}, auth_token="auth", broker="indmoney")

    assert (success, status, response["message"]) == (False, 400, "Failed to place smart order"), response


def test_close_all_slices_each_position_and_goes_on_past_a_failed_one(monkeypatch):
    sent = _broker(monkeypatch, 0, ["ok", "refused", "ok"])
    rows = [{"security_id": "1", "net_qty": 3900}, {"security_id": "2", "net_qty": -65}]
    monkeypatch.setattr(order_api, "get_positions", lambda *a, **k: rows)
    monkeypatch.setattr(order_api, "get_symbol", lambda token, exchange: SYMBOL)
    monkeypatch.setattr(order_api, "_position_exchange", lambda position: "NFO")

    response, status = order_api.close_all_positions("key", "auth")

    assert sent == [("SELL", 1755), ("SELL", 1755), ("BUY", 65)]
    assert status == 500 and "1755 of 3900" in response["message"]
