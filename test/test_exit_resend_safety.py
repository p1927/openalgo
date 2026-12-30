"""Resends of exit, cancel, change and GTT requests (Trade D859): a close is never sent twice over.

The real routes, schemas, key store and close services; the broker is a fake, so no order leaves.
"""

import threading
import uuid
from types import SimpleNamespace

import pytest
from flask import Flask

import blueprints.orders as orders_blueprint
import blueprints.scalping as scalping_blueprint
import utils.session
from database import idempotency_db, settings_db
from limiter import limiter
from restx_api import api_v1_bp, idempotency_key
from restx_api import cancel_all_order as cancel_all_route
from restx_api import cancel_gtt_order as cancel_gtt_route
from restx_api import cancel_order as cancel_route
from restx_api import close_position as close_route
from restx_api import modify_gtt_order as modify_gtt_route
from restx_api import modify_order as modify_route
from restx_api import place_gtt_order as place_gtt_route
from services import close_position_service as closes
from services import order_router_service as router
from services import place_smart_order_service as smart
from utils import httpx_client

GTT = {
    "apikey": "k",
    "strategy": "s",
    "exchange": "NSE",
    "symbol": "SBIN",
    "trigger_type": "SINGLE",
    "action": "SELL",
    "product": "CNC",
    "quantity": 1,
    "pricetype": "LIMIT",
    "price": 700,
    "triggerprice_sl": 710,
    "triggerprice_tg": 0,
    "stoploss": 700,
    "target": 0,
}
CHANGE = {
    "apikey": "k",
    "strategy": "s",
    "exchange": "NSE",
    "symbol": "SBIN",
    "orderid": "9",
    "action": "SELL",
    "product": "MIS",
    "pricetype": "LIMIT",
    "price": 700,
    "quantity": 1,
    "disclosed_quantity": 0,
    "trigger_price": 0,
}
API = {
    "placegttorder": (place_gtt_route, "place_gtt_order", GTT),
    "modifygttorder": (modify_gtt_route, "modify_gtt_order", {**GTT, "trigger_id": "7"}),
    "cancelgttorder": (
        cancel_gtt_route,
        "cancel_gtt_order",
        {"apikey": "k", "strategy": "s", "trigger_id": "7"},
    ),
    "modifyorder": (modify_route, "modify_order", CHANGE),
    "cancelorder": (cancel_route, "cancel_order", {"apikey": "k", "strategy": "s", "orderid": "9"}),
    "cancelallorder": (cancel_all_route, "cancel_all_orders", {"apikey": "k", "strategy": "s"}),
    "closeposition": (close_route, "close_position", {"apikey": "k", "strategy": "s"}),
}
DONE = (True, {"status": "success", "orderid": "1"}, 200)


class Calls:
    def __init__(self, *answers):
        self.count = 0
        self.answers = list(answers) or [DONE]

    def __call__(self, *args, **kwargs):
        self.count += 1
        answer = self.answers[min(self.count, len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def app(monkeypatch):
    idempotency_db.init_db()
    settings_db.init_db()
    monkeypatch.setattr(idempotency_key, "verify_api_key", lambda key: "user")
    monkeypatch.setattr(utils.session, "is_session_valid", lambda: True)
    app = Flask(__name__)
    app.config.update(SECRET_KEY="t", RATELIMIT_ENABLED=False, TESTING=True)
    limiter.init_app(app)
    for blueprint in (api_v1_bp, orders_blueprint.orders_bp, scalping_blueprint.scalping_bp):
        app.register_blueprint(blueprint)
    return app


def logged_in(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "user"
        session["broker"] = "zerodha"
    return client


def new_key():
    return uuid.uuid4().hex


# --- every route takes the one key ---------------------------------------------------------


@pytest.mark.parametrize("name", list(API))
def test_api_lost_reply_retry_runs_once(app, monkeypatch, name):
    module, function, body = API[name]
    calls = Calls()
    monkeypatch.setattr(module, function, calls)
    client, key = app.test_client(), new_key()
    first = client.post(f"/api/v1/{name}", json={**body, "idempotency_key": key})
    again = client.post(f"/api/v1/{name}", json={**body, "idempotency_key": key})
    assert (first.status_code, calls.count) == (200, 1), first.get_json()
    assert again.get_json() == {**first.get_json(), "replayed": True}
    client.post(f"/api/v1/{name}", json={**body, "idempotency_key": new_key()})
    client.post(f"/api/v1/{name}", json=body)
    assert calls.count == 3  # an intentional repeat is not held back


@pytest.mark.parametrize("name", list(API))
def test_api_definite_failure_may_be_retried_and_unknown_may_not(app, monkeypatch, name):
    module, function, body = API[name]
    refused = (False, {"status": "error", "message": "no"}, 400)
    lost = (False, {"status": "error", "message": "no reply"}, 502)
    calls = Calls(refused, lost, DONE)
    monkeypatch.setattr(module, function, calls)
    client, sent = app.test_client(), {**body, "idempotency_key": new_key()}
    codes = [client.post(f"/api/v1/{name}", json=sent).status_code for _ in range(3)]
    assert codes == [400, 502, 502]
    assert calls.count == 2


WEB = {
    "/close_all_positions": ("services.close_position_service.close_position", {}),
    "/cancel_all_orders": ("services.cancel_all_order_service.cancel_all_orders", {}),
    "/cancel_order": ("services.cancel_order_service.cancel_order", {"orderid": "9"}),
    "/modify_order": ("services.modify_order_service.modify_order", {"orderid": "9"}),
    "/modify_gtt_order": (
        "services.modify_gtt_order_service.modify_gtt_order",
        {k: v for k, v in {**GTT, "trigger_id": "7"}.items() if k != "apikey"},
    ),
    "/cancel_gtt_order": (
        "services.cancel_gtt_order_service.cancel_gtt_order",
        {"trigger_id": "7"},
    ),
}


@pytest.mark.parametrize("path", list(WEB))
def test_web_lost_reply_retry_runs_once(app, monkeypatch, path):
    target, body = WEB[path]
    calls = Calls()
    monkeypatch.setattr(target, calls)
    monkeypatch.setattr(orders_blueprint, "get_auth_token", lambda user: "t")
    monkeypatch.setattr(orders_blueprint, "get_analyze_mode", lambda: False)
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)
    client, sent = logged_in(app), {**body, "idempotency_key": new_key()}
    first = client.post(path, json=sent)
    again = client.post(path, json=sent)
    assert (first.status_code, calls.count) == (200, 1), first.get_json()
    assert again.get_json()["replayed"] is True
    client.post(path, json=body)
    assert calls.count == 2


@pytest.mark.parametrize("path", ["close_leg", "close_all", "cancel_all"])
def test_scalping_exit_repeat_runs_once(app, monkeypatch, path):
    calls = Calls((None, None, None, {"status": "success", "message": "done"}, 200))
    monkeypatch.setattr(scalping_blueprint, "_resolve_session_auth", calls)
    leg = {
        "symbol": "NIFTY28OCT2525000CE",
        "exchange": "NFO",
        "action": "SELL",
        "product": "NRML",
        "quantity": 75,
    }
    client, sent = logged_in(app), {**leg, "idempotency_key": new_key()}
    client.post(f"/scalping/api/{path}", json=sent)
    again = client.post(f"/scalping/api/{path}", json=sent)
    assert calls.count == 1
    assert again.get_json()["replayed"] is True


# --- two requests for one position ----------------------------------------------------------


class LaggingBroker:
    """A position book that never shows the fill, and a send that can be held open."""

    def __init__(self, held, *answers):
        self.held = held
        self.sent: list[tuple[str, int]] = []
        self.answers = list(answers)
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def place_smartorder_api(self, data, auth):
        self.sent.append(("SELL" if self.held > 0 else "BUY", abs(self.held)))
        self.entered.set()
        assert self.release.wait(10)
        answer = self.answers.pop(0) if self.answers else "ok"
        if answer == "lost":
            httpx_client._watch.lost.append("POST broker")
            return None, {"status": "error", "message": "timed out"}, None
        if answer == "partial":
            said = {"status": "error", "message": "Exit only partly sent", "closed_quantity": 25}
            return SimpleNamespace(status=502), said, None
        if answer == "refused":
            return SimpleNamespace(status=400), {"status": "error", "message": "no"}, None
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(status=200), {"status": "success"}, "101"


@pytest.fixture
def live(app, monkeypatch):
    """Live mode on a fake broker, with every door going through its real close code."""

    def build(held, *answers):
        broker = LaggingBroker(held, *answers)
        for module in (smart, closes):
            monkeypatch.setattr(module, "import_broker_module", lambda name: broker)
            monkeypatch.setattr(module, "get_analyze_mode", lambda: False)
            monkeypatch.setattr(module, "get_auth_token_broker", lambda key: ("t", "zerodha"))
        monkeypatch.setattr(router, "hold_for_approval", lambda *a, **k: None)
        monkeypatch.setattr(router, "refuse_unless_auto", lambda *a, **k: None)
        monkeypatch.setattr(closes, "hedge_uncovered_by", lambda *a: None)
        monkeypatch.setattr(smart, "_name_leftovers", lambda *a: None)
        monkeypatch.setattr(orders_blueprint, "get_analyze_mode", lambda: False)
        monkeypatch.setattr(orders_blueprint, "get_auth_token", lambda user: "t")
        monkeypatch.setattr(orders_blueprint, "_key_after_send", lambda user: None)
        monkeypatch.setattr(
            orders_blueprint,
            "dynamic_import",
            lambda *a: {"place_smartorder_api": broker.place_smartorder_api},
        )
        monkeypatch.setattr("services.reduce_only_service.leftover_stops", lambda *a, **k: "")
        return broker

    return build


POSITION = {"symbol": "SBIN", "exchange": "NSE", "product": "MIS"}


def named_close():
    """Flow's Close Positions node naming one symbol (in process: the REST schema takes none)."""
    _ok, body, status = closes.close_position(dict(POSITION), api_key="k")
    return SimpleNamespace(status_code=status, get_json=lambda: body)


SMART = {
    **POSITION,
    "apikey": "k",
    "strategy": "s",
    "action": "BUY",
    "quantity": 0,
    "position_size": 0,
}
DOORS = {
    "web": lambda app, extra: logged_in(app).post("/close_position", json={**POSITION, **extra}),
    "smart": lambda app, extra: app.test_client().post(
        "/api/v1/placesmartorder", json={**SMART, **extra}
    ),
    "flow": lambda app, extra: named_close(),
}


@pytest.mark.parametrize("held,side", [(75, "SELL"), (-75, "BUY")], ids=["long", "short"])
@pytest.mark.parametrize("first_door", list(DOORS))
@pytest.mark.parametrize("second_door", list(DOORS))
def test_a_second_exit_while_the_first_is_being_sent_sends_nothing(
    app, live, held, side, first_door, second_door
):
    broker = live(held)
    broker.release.clear()
    first: dict = {}
    thread = threading.Thread(target=lambda: first.update(r=DOORS[first_door](app, {})))
    thread.start()
    assert broker.entered.wait(10)
    broker.entered.clear()
    other: dict = {}
    second = threading.Thread(
        target=lambda: other.update(r=DOORS[second_door](app, {"idempotency_key": new_key()}))
    )
    second.start()
    second.join(3)
    was_waiting = second.is_alive()
    broker.release.set()
    thread.join(10)
    second.join(10)
    assert not was_waiting  # refused at once, not queued behind the first
    assert broker.sent == [(side, 75)]
    assert first["r"].status_code == 200, first["r"].get_json()
    assert other["r"].status_code == 409, other["r"].get_json()
    assert "already being sent" in other["r"].get_json()["message"]


@pytest.mark.parametrize("held", [75, -75], ids=["long", "short"])
# The smart-order API door was already keyed (D850, test_order_idempotency.py).
@pytest.mark.parametrize("door", ["web"])
def test_a_retry_before_the_book_moves_sends_nothing(app, live, door, held):
    broker = live(held)
    extra = {"idempotency_key": new_key()}
    DOORS[door](app, extra)
    again = DOORS[door](app, extra)
    assert len(broker.sent) == 1
    assert again.get_json()["replayed"] is True


@pytest.mark.parametrize("door", ["web"])
def test_a_lost_broker_reply_reads_unknown_and_its_retry_sends_nothing(app, live, door):
    broker = live(75, "lost")
    extra = {"idempotency_key": new_key()}
    first = DOORS[door](app, extra)
    again = DOORS[door](app, extra)
    assert first.status_code == 502, first.get_json()
    assert "may" in first.get_json()["message"].lower()
    assert again.get_json()["replayed"] is True
    assert len(broker.sent) == 1


@pytest.mark.parametrize("held", [75, -75], ids=["long", "short"])
def test_a_partly_sent_exit_is_not_resent_and_the_rest_can_still_be_closed(app, live, held):
    broker = live(held, "partial")
    extra = {"idempotency_key": new_key()}
    first = DOORS["web"](app, extra)
    again = DOORS["web"](app, extra)
    assert first.get_json()["closed_quantity"] == 25
    assert again.get_json()["replayed"] is True
    assert len(broker.sent) == 1
    assert DOORS["web"](app, {"idempotency_key": new_key()}).status_code == 200  # a new press
    assert len(broker.sent) == 2


@pytest.mark.parametrize("failure", ["refused", RuntimeError("boom")], ids=["refused", "crash"])
@pytest.mark.parametrize("door", list(DOORS))
def test_a_failed_exit_does_not_keep_the_next_one_out(app, live, door, failure):
    broker = live(75, failure)
    first = DOORS[door](app, {})
    again = DOORS[door](app, {})
    assert first.status_code >= 400
    assert again.status_code == 200, again.get_json()
    assert len(broker.sent) == 2
    assert not closes._exiting


def test_exits_of_other_positions_and_sized_orders_are_not_held(app, live):
    broker = live(75)
    with closes.exit_claim("zerodha", "SBIN", "NSE", "MIS") as is_ours:
        assert is_ours
        other = DOORS["smart"](app, {"symbol": "INFY"})
        sized = DOORS["smart"](app, {"quantity": 1})  # carries its own size: not a pure close
        held = DOORS["smart"](app, {})
    assert (other.status_code, sized.status_code, held.status_code) == (200, 200, 409)
    assert len(broker.sent) == 2
