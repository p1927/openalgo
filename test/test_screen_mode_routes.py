"""A screen's cancel, modify, close and stop say which mode it showed.

A tab still saying Analyze after the switch was made elsewhere must not act on the live broker.
"""

from __future__ import annotations

import pytest
from flask import Flask

import blueprints.orders as orders_views
import blueprints.scalping as scalping_views
import database.settings_db as settings_db
import services.cancel_all_order_service as cancel_all_service
import services.cancel_gtt_order_service as cancel_gtt_service
import services.cancel_order_service as cancel_service
import services.modify_gtt_order_service as modify_gtt_service
import services.modify_order_service as modify_service
import services.scalping_risk_monitor_service as risk_monitor
import utils.latency_monitor as latency_monitor
import utils.session as sessions
from limiter import limiter

LEG = {"symbol": "NIFTY30DEC26FUT", "exchange": "NFO", "product": "NRML"}
# route, method, body
ACTIONS = [
    ("/cancel_all_orders", "post", {}),
    ("/cancel_order", "post", {"orderid": "1"}),
    ("/modify_order", "post", {"orderid": "1"}),
    ("/cancel_gtt_order", "post", {"trigger_id": "1"}),
    ("/modify_gtt_order", "post", {"trigger_id": "1"}),
    ("/scalping/api/cancel_all", "post", {}),
    ("/scalping/api/close_all", "post", {}),
    ("/scalping/api/close_leg", "post", {**LEG, "action": "SELL", "quantity": 1}),
    ("/scalping/api/sl", "post", {**LEG, "initial_sl": 1}),
    ("/scalping/api/sl", "delete", LEG),
    ("/scalping/api/sl/arm_again", "post", LEG),
]


@pytest.fixture
def screen(monkeypatch):
    """A signed-in browser, and whether anything got past the mode check."""
    reached: list[str] = []

    def reach(*_args, **_kwargs):
        reached.append("sent")
        return True, {"status": "success", "canceled_orders": []}, 200

    def stop_here(*_args, **_kwargs):
        reached.append("sent")
        return None, None, None, {"status": "error"}, 418

    monkeypatch.setattr(sessions, "is_session_valid", lambda: True)
    monkeypatch.setattr(latency_monitor, "_log_latency_async", lambda *_, **__: None)
    monkeypatch.setattr(orders_views, "get_auth_token", lambda _user: "token")
    for module, name in (
        (cancel_all_service, "cancel_all_orders"),
        (cancel_service, "cancel_order"),
        (modify_service, "modify_order"),
        (cancel_gtt_service, "cancel_gtt_order"),
        (modify_gtt_service, "modify_gtt_order"),
    ):
        monkeypatch.setattr(module, name, reach)
    monkeypatch.setattr(orders_views.ModifyGTTOrderSchema, "load", lambda _self, data: data)
    monkeypatch.setattr(scalping_views, "_resolve_session_auth", stop_here)

    class Monitor:
        def __getattr__(self, _name):
            return lambda *_a, **_k: reached.append("sent") or {"ok": True}

    monkeypatch.setattr(risk_monitor, "get_scalping_risk_monitor", Monitor)
    monkeypatch.setattr(scalping_views, "_notify_risk_monitor", lambda: None)

    app = Flask(__name__)
    app.secret_key = "test-only"
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)
    app.register_blueprint(orders_views.orders_bp)
    app.register_blueprint(scalping_views.scalping_bp)
    with app.test_client() as browser:
        with browser.session_transaction() as signed_in:
            signed_in["user"], signed_in["broker"] = "trader", "any"
        yield browser, reached


def now_in(monkeypatch, mode):
    monkeypatch.setattr(settings_db, "_settings_cache", {"analyze_mode": mode == "sandbox"})


@pytest.mark.parametrize(("route", "method", "body"), ACTIONS)
@pytest.mark.parametrize(("screen_mode", "now"), [("sandbox", "live"), ("live", "sandbox")])
def test_an_action_from_the_other_mode_does_nothing(
    screen, monkeypatch, route, method, body, screen_mode, now
):
    browser, reached = screen
    now_in(monkeypatch, now)

    answer = getattr(browser, method)(route, json={**body, "mode": screen_mode})

    assert (answer.status_code, reached) == (409, [])
    assert answer.get_json()["code"] == "mode_changed"


@pytest.mark.parametrize(("route", "method", "body"), ACTIONS)
@pytest.mark.parametrize("named", [True, False])
def test_an_action_of_the_current_mode_goes_on(screen, monkeypatch, route, method, body, named):
    browser, reached = screen
    now_in(monkeypatch, "live")

    getattr(browser, method)(route, json={**body, **({"mode": "live"} if named else {})})

    assert reached


def test_a_paper_modify_can_say_so_over_the_api():
    """The chart's modify sends require_analyze; the schema keeps it for the service's refusal."""
    from restx_api.schemas import ModifyOrderSchema

    order = ModifyOrderSchema().load(
        {
            "apikey": "k",
            "strategy": "s",
            "exchange": "NSE",
            "symbol": "SBIN",
            "orderid": "1",
            "action": "BUY",
            "product": "MIS",
            "pricetype": "LIMIT",
            "price": 1,
            "quantity": 1,
            "disclosed_quantity": 0,
            "trigger_price": 0,
            "require_analyze": True,
        }
    )

    assert order["require_analyze"] is True


@pytest.mark.parametrize("analyze", [True, False])
def test_every_mode_switch_tells_the_open_screens(monkeypatch, analyze):
    """The web, REST and Telegram switches all pass here: a badge must not stay on the old mode."""
    import extensions
    import services.analyzer_service as analyzer_service

    stored = {"mode": not analyze}
    emits: list[tuple] = []
    monkeypatch.setattr(analyzer_service, "get_analyze_mode", lambda: stored["mode"])
    monkeypatch.setattr(analyzer_service, "set_analyze_mode", lambda mode: stored.update(mode=mode))
    monkeypatch.setattr(analyzer_service, "_reconcile_sandbox", lambda *_, **__: None)
    monkeypatch.setattr(analyzer_service, "was_analyze_mode", lambda: not analyze)
    monkeypatch.setattr(analyzer_service, "warn_left_behind", lambda *_: None)
    monkeypatch.setattr(extensions, "emit_from_any_thread", lambda *a, **_: emits.append(a))

    analyzer_service.apply_analyze_mode(analyze)

    assert emits == [("app_mode_changed", {"analyze_mode": analyze})]
