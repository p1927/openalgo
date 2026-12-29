"""A quantity is a whole number: it is refused, never rounded down or passed on as sent."""

import pytest
from marshmallow import ValidationError

from restx_api.schemas import (
    BasketOrderSchema,
    OptionsMultiOrderSchema,
    OptionsOrderSchema,
    OrderSchema,
    SmartOrderSchema,
    SplitOrderSchema,
)
from services import modify_gtt_order_service, modify_order_service

BASE = {"apikey": "k", "strategy": "s"}
CONTRACT = {"exchange": "NFO", "symbol": "NIFTY28NOV24FUT", "action": "BUY"}
OPTION = {
    **BASE,
    "underlying": "NIFTY",
    "exchange": "NSE_INDEX",
    "offset": "ATM",
    "option_type": "CE",
    "action": "BUY",
    "quantity": 65,
}
LEG = {"offset": "ATM", "option_type": "CE", "action": "BUY", "quantity": 65}


def _multi(**leg):
    return {**BASE, "underlying": "NIFTY", "exchange": "NSE_INDEX", "legs": [{**LEG, **leg}]}


@pytest.mark.parametrize(
    ("schema", "body"),
    [
        (OptionsOrderSchema(), {**OPTION, "quantity": 130.9}),
        (OptionsOrderSchema(), {**OPTION, "quantity": True}),
        (OptionsOrderSchema(), {**OPTION, "splitsize": 65.5}),
        (OptionsMultiOrderSchema(), _multi(quantity=65.5)),
        (OptionsMultiOrderSchema(), _multi(splitsize=1.5)),
        (SplitOrderSchema(), {**BASE, **CONTRACT, "quantity": 130, "splitsize": 65.5}),
        (OrderSchema(), {**BASE, **CONTRACT, "quantity": True}),
        (OrderSchema(), {**BASE, **CONTRACT, "quantity": 65, "disclosed_quantity": 1.5}),
        (BasketOrderSchema(), {**BASE, "orders": [{**CONTRACT, "quantity": True}]}),
        (SmartOrderSchema(), {**BASE, **CONTRACT, "quantity": 65, "position_size": 65.5}),
        (SmartOrderSchema(), {**BASE, **CONTRACT, "quantity": 65, "position_size": True}),
    ],
)
def test_fraction_or_boolean_quantity_is_refused(schema, body):
    with pytest.raises(ValidationError):
        schema.load(body)


def test_whole_quantities_still_load_as_integers():
    assert OptionsOrderSchema().load({**OPTION, "quantity": "130"})["quantity"] == 130
    assert OptionsOrderSchema().load({**OPTION, "quantity": 130.0})["quantity"] == 130
    smart = SmartOrderSchema().load({**BASE, **CONTRACT, "quantity": "0", "position_size": "-65"})
    assert (smart["quantity"], smart["position_size"]) == (0, -65)
    crypto = {**BASE, "exchange": "CRYPTO", "symbol": "BTCUSD", "action": "BUY"}
    assert OrderSchema().load({**crypto, "quantity": 0.5})["quantity"] == 0.5


def _modify(monkeypatch, quantity, *, exchange="NFO", analyze=False):
    """Run a modify with a fake broker, returning (result, quantities that reached it)."""
    sent = []

    class Broker:
        @staticmethod
        def modify_order(data, auth):
            sent.append(data["quantity"])
            return {"status": "success"}, 200

    monkeypatch.setattr(modify_order_service, "get_analyze_mode", lambda: analyze)
    monkeypatch.setattr(modify_order_service, "import_broker_module", lambda name: Broker)
    monkeypatch.setattr(modify_order_service.bus, "publish", lambda event: None)
    monkeypatch.setattr(
        "services.sandbox_service.sandbox_modify_order",
        lambda data, *a: (sent.append(data["quantity"]) or True, {"status": "success"}, 200),
    )
    data = {"orderid": "1", "exchange": exchange, "symbol": "X", "quantity": quantity}
    result = modify_order_service.modify_order_with_auth(
        data, "token", "fake", {**data, "apikey": "k"}
    )
    return result, sent


@pytest.mark.parametrize("analyze", [False, True])
@pytest.mark.parametrize("quantity", [65.5, "65.5", 0, -65, None, "abc", True, "nan", "inf"])
def test_modify_refuses_a_bad_quantity_before_it_is_sent(monkeypatch, quantity, analyze):
    (success, response, status), sent = _modify(monkeypatch, quantity, analyze=analyze)
    assert (success, status, sent) == (False, 400, [])
    assert "Quantity" in response["message"]


@pytest.mark.parametrize(("quantity", "exchange"), [(130, "NFO"), ("130", "NFO"), (0.5, "CRYPTO")])
def test_modify_sends_a_good_quantity_unchanged(monkeypatch, quantity, exchange):
    (success, _, status), sent = _modify(monkeypatch, quantity, exchange=exchange)
    assert (success, status, sent) == (True, 200, [quantity])


def _modify_gtt(monkeypatch, quantity, *, exchange="NFO", analyze=False):
    """Run a GTT modify as the app's route does (no schema), with a fake broker and sandbox."""
    sent = []

    class Broker:
        @staticmethod
        def modify_gtt_order(data, auth):
            sent.append(data["quantity"])
            return {"trigger_id": "1"}, 200

    monkeypatch.setattr(modify_gtt_order_service, "get_analyze_mode", lambda: analyze)
    monkeypatch.setattr(modify_gtt_order_service, "import_broker_gtt_module", lambda name: Broker)
    monkeypatch.setattr(modify_gtt_order_service.bus, "publish", lambda event: None)
    monkeypatch.setattr(
        "services.place_gtt_order_service._fetch_last_price_for_sandbox", lambda *a: 0
    )
    monkeypatch.setattr(
        "services.sandbox_service.sandbox_modify_gtt_order",
        lambda tid, data, *a: (sent.append(data["quantity"]) or True, {"status": "success"}, 200),
    )
    data = {"trigger_id": "1", "exchange": exchange, "symbol": "X", "quantity": quantity}
    result = modify_gtt_order_service.modify_gtt_order_with_auth(
        data, "token", "fake", {**data, "apikey": "k"}
    )
    return result, sent


@pytest.mark.parametrize("analyze", [False, True])
@pytest.mark.parametrize("quantity", [65.5, 0, -65, None, "abc", True])
def test_gtt_modify_refuses_a_bad_quantity_before_it_is_sent(monkeypatch, quantity, analyze):
    (success, response, status), sent = _modify_gtt(monkeypatch, quantity, analyze=analyze)
    assert (success, status, sent) == (False, 400, [])
    assert "Quantity" in response["message"]


@pytest.mark.parametrize(("quantity", "exchange"), [(130, "NFO"), ("130", "NFO"), (0.5, "CRYPTO")])
def test_gtt_modify_sends_a_good_quantity_unchanged(monkeypatch, quantity, exchange):
    (success, _, status), sent = _modify_gtt(monkeypatch, quantity, exchange=exchange)
    assert (success, status, sent) == (True, 200, [quantity])
