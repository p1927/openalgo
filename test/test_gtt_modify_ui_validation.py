"""The app's GTT modify route validates prices and triggers as the REST API does."""

import inspect

import pytest
from flask import Flask

import blueprints.orders as orders
from services import modify_gtt_order_service


def _post(monkeypatch, **fields):
    sent = []
    monkeypatch.setattr(orders, "get_auth_token", lambda user: "token")
    monkeypatch.setattr(orders, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        modify_gtt_order_service,
        "modify_gtt_order",
        lambda order_data, **kw: (sent.append(order_data) or True, {"status": "success"}, 200),
    )
    app = Flask(__name__)
    app.secret_key = "t"
    body = {"trigger_id": "1", "symbol": "SBIN", "exchange": "NSE", "trigger_type": "SINGLE",
            "action": "SELL", "product": "CNC", "quantity": 1, "pricetype": "LIMIT", "price": 100, "triggerprice_sl": 95, "triggerprice_tg": 0,
            "stoploss": None, "target": None, **fields}
    with app.test_request_context("/modify_gtt_order", method="POST", json=body):
        orders.session.update(user="u", broker="fake")
        _, status = inspect.unwrap(orders.modify_gtt_order_ui)()
    return status, sent


@pytest.mark.parametrize("field", ["price", "triggerprice_sl", "triggerprice_tg"])
@pytest.mark.parametrize("value", [-1, "nan", "inf", "abc"])
def test_a_bad_price_or_trigger_is_refused_before_it_is_sent(monkeypatch, field, value):
    assert _post(monkeypatch, **{field: value}) == (400, [])


@pytest.mark.parametrize("field", ["stoploss", "target"])
def test_a_non_number_stoploss_or_target_is_refused(monkeypatch, field):
    assert _post(monkeypatch, **{field: "nan"}) == (400, [])


def test_the_dialog_payload_is_sent(monkeypatch):
    status, sent = _post(monkeypatch)
    assert status == 200
    assert (sent[0]["price"], sent[0]["triggerprice_sl"], sent[0]["stoploss"]) == (100.0, 95.0, None)
