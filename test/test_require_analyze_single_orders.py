"""A paper order is never sent live by placeorder/smartorder, and the API cannot switch the platform to live."""

from unittest.mock import patch

from restx_api.schemas import OrderSchema, PlaceGTTOrderSchema, SmartOrderSchema
from services import analyzer_service
from services import place_gtt_order_service as gtt
from services import place_order_service as single
from services import place_smart_order_service as smart

ORDER = {"apikey": "k", "strategy": "s", "symbol": "SBIN", "exchange": "NSE", "action": "BUY", "quantity": 1}
GTT = {**ORDER, "trigger_type": "SINGLE", "product": "CNC", "price": 0, "pricetype": "MARKET", "triggerprice_sl": 90}


def test_placeorder_require_analyze_refuses_the_live_pipe():
    body = OrderSchema().load({**ORDER, "require_analyze": True})
    with (
        patch.object(single, "get_analyze_mode", return_value=False),
        patch.object(single, "import_broker_module") as broker,
    ):
        ok, response, status = single.place_order_with_auth(body, "token", "zerodha", body)
    assert (ok, status) == (False, 409), response
    broker.assert_not_called()


def test_smartorder_require_analyze_refuses_the_live_pipe():
    body = SmartOrderSchema().load({**ORDER, "position_size": 1, "require_analyze": True})
    with (
        patch.object(smart, "get_analyze_mode", return_value=False),
        patch.object(smart, "import_broker_module") as broker,
    ):
        ok, response, status = smart.place_smart_order_with_auth(body, "token", "zerodha", body)
    assert (ok, status) == (False, 409), response
    broker.assert_not_called()


def test_require_analyze_order_still_fills_in_the_sandbox():
    body = OrderSchema().load({**ORDER, "require_analyze": True})
    with (
        patch.object(single, "get_analyze_mode", return_value=True),
        patch("services.sandbox_service.sandbox_place_order", return_value=(True, {"orderid": "1"}, 200)) as sandbox,
        patch.object(single.bus, "publish"),
    ):
        ok, _, status = single.place_order_with_auth(body, "token", "zerodha", body)
    assert (ok, status) == (True, 200)
    sandbox.assert_called_once()


def test_placegttorder_require_analyze_refuses_the_live_pipe():
    body = PlaceGTTOrderSchema().load({**GTT, "require_analyze": True})
    with (
        patch.object(gtt, "get_analyze_mode", return_value=False),
        patch.object(gtt, "import_broker_gtt_module") as broker,
    ):
        ok, response, status = gtt.place_gtt_order_with_auth(body, "token", "zerodha", body)
    assert (ok, status) == (False, 409), response
    broker.assert_not_called()


def _api_toggle(mode):
    from database.order_mode import OrderMode

    with (
        patch.object(analyzer_service, "get_auth_token_broker", return_value=("token", "zerodha")),
        patch("database.auth_db.verify_api_key", return_value="u1"),
        patch("services.order_router_service.get_order_mode", return_value=OrderMode.AUTO),
        patch("services.order_router_service.verify_api_key", return_value="u1"),
        patch.object(analyzer_service, "toggle_analyzer_mode_with_auth", return_value=(True, {}, 200)) as toggle,
        patch.object(analyzer_service.log_executor, "submit"),
    ):
        ok, _, status = analyzer_service.toggle_analyzer_mode({"mode": mode}, api_key="key")
    return ok, status, toggle.called


def test_api_key_cannot_switch_to_live_but_can_switch_to_analyze():
    assert _api_toggle(False) == (False, 403, False)
    assert _api_toggle(True) == (True, 200, True)


def test_analyzer_status_says_whether_a_live_strategy_run_is_open():
    for answer in (True, False, None):
        with (
            patch.object(analyzer_service, "get_analyze_mode", return_value=True),
            patch.object(analyzer_service, "has_open_live_run", return_value=answer),
            patch.object(analyzer_service, "db_session"),
            patch.object(analyzer_service.log_executor, "submit"),
        ):
            ok, response, _ = analyzer_service.get_analyzer_status_with_auth({}, "token", "zerodha", {})
        assert ok and response["data"]["live_strategy_running"] is answer


def test_cancelorder_api_passes_require_analyze_to_the_service():
    from flask import Flask

    from restx_api import cancel_order as resource

    app = Flask(__name__)
    body = {"apikey": "k", "strategy": "s", "orderid": "1", "require_analyze": True}
    with (
        app.test_request_context(json=body, method="POST"),
        patch.object(resource, "cancel_order", return_value=(True, {"status": "success"}, 200)) as service,
    ):
        resource.CancelOrder.post.__wrapped__(resource.CancelOrder())

    assert service.call_args.kwargs["require_analyze"] is True
