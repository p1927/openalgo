import inspect
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import database.auth_db as auth_db
import services.order_router_service as order_router_service
import services.pending_order_execution_service as execution_service
from services.action_center_service import parse_pending_order
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE


def _configure_execution(monkeypatch, api_type, order_data, broker):
    pending_order = SimpleNamespace(
        status="approved",
        order_data=json.dumps(order_data),
        api_type=api_type,
        user_id="test-user",
    )
    updates = []

    monkeypatch.setattr(
        execution_service,
        "get_pending_order_by_id",
        lambda pending_order_id: pending_order,
    )
    # The execution claim is a conditional UPDATE on the pending_orders row,
    # which this in-memory order does not have. Tests of the claim itself live
    # in test_gthread_strategy_action_center.py.
    monkeypatch.setattr(
        execution_service,
        "claim_pending_order_for_execution",
        lambda pending_order_id: True,
    )
    monkeypatch.setattr(
        execution_service,
        "get_api_key_for_tradingview",
        lambda user_id: "test-api-key",
    )
    monkeypatch.setattr(
        execution_service,
        "get_auth_token",
        lambda user_id: "test-auth-token",
    )
    monkeypatch.setattr(
        execution_service,
        "update_broker_status",
        lambda pending_order_id, broker_order_id, broker_status, not_placed=None: updates.append(
            (pending_order_id, broker_order_id, broker_status)
        ),
    )

    class AuthQuery:
        def filter_by(self, **kwargs):
            assert kwargs == {"name": "test-user"}
            return self

        def first(self):
            return SimpleNamespace(broker=broker)

    monkeypatch.setattr(auth_db, "Auth", SimpleNamespace(query=AuthQuery()))
    # The token check asks the real broker plugin: these tests have a token that works.
    monkeypatch.setattr(execution_service, "check_token", lambda broker, token: ("valid", ""))
    return updates


def _pending_for_display(api_type, order_data):
    return SimpleNamespace(
        id=42,
        user_id="test-user",
        api_type=api_type,
        order_data=json.dumps(order_data),
        status="pending",
        created_at_ist="2026-07-10 12:00:00 IST",
        approved_at_ist=None,
        approved_by=None,
        rejected_at_ist=None,
        rejected_by=None,
        rejected_reason=None,
        broker_order_id=None,
        broker_status=None,
    )


def test_options_multiorder_dispatch_tracks_nested_child_orders(monkeypatch):
    order_data = {
        "strategy": "iron-condor",
        "underlying": "NIFTY",
        "exchange": "NSE_INDEX",
        "expiry_date": "30JUL26",
        "legs": [{"action": "BUY"}, {"action": "SELL"}],
    }
    updates = _configure_execution(monkeypatch, "optionsmultiorder", order_data, "zerodha")

    def fake_place_options_multiorder(**kwargs):
        assert kwargs == {
            "multiorder_data": order_data,
            "api_key": "test-api-key",
            "auth_token": "test-auth-token",
            "broker": "zerodha",
        }
        return (
            True,
            {
                "status": "success",
                "results": [
                    {"status": "success", "orderid": "ORDER-1"},
                    {
                        "status": "success",
                        "split_results": [
                            {"status": "success", "orderid": "ORDER-2"},
                            {"status": "error", "message": "rejected"},
                        ],
                    },
                ],
            },
            200,
        )

    monkeypatch.setitem(
        sys.modules,
        "services.options_multiorder_service",
        SimpleNamespace(place_options_multiorder=fake_place_options_multiorder),
    )

    success, response, status_code = execution_service.execute_approved_order(42)

    assert success is True
    assert status_code == 200
    assert response["broker_order_ids"] == ["ORDER-1", "ORDER-2"]
    assert response["broker_order_id"] == "ORDER-1,ORDER-2"
    assert updates == [(42, "ORDER-1,ORDER-2", "partial")]


def test_options_multiorder_rejects_when_no_child_order_was_submitted(monkeypatch):
    updates = _configure_execution(
        monkeypatch,
        "optionsmultiorder",
        {"underlying": "NIFTY", "exchange": "NSE_INDEX", "legs": [{"action": "BUY"}]},
        "zerodha",
    )
    monkeypatch.setitem(
        sys.modules,
        "services.options_multiorder_service",
        SimpleNamespace(
            place_options_multiorder=lambda **kwargs: (
                True,
                {
                    "status": "success",
                    "results": [{"status": "error", "message": "rejected"}],
                },
                200,
            )
        ),
    )

    success, response, status_code = execution_service.execute_approved_order(42)

    assert success is False
    assert status_code == 502
    assert response["status"] == "error"
    assert response["message"] == "No child orders were submitted successfully"
    assert updates == [(42, None, "rejected")]


def _fake_broker(replies):
    """``place_order_api`` answering per symbol: an HTTP status, or an exception (a lost reply)."""

    def place_order_api(data, auth):
        reply = replies[data["symbol"]]
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(status=reply), {"message": "no"}, f"ID-{data['symbol']}" if reply == 200 else None

    return SimpleNamespace(place_order_api=place_order_api)


@pytest.mark.parametrize(
    "replies, expected",
    [
        ({"A": TimeoutError("lost")}, (None, "rejected")),
        ({"A": 500}, (None, "rejected")),
        ({"A": 408}, (None, "rejected")),
        ({"A": 400}, (None, "no_orders")),
        ({"A": 400, "B": TimeoutError("lost")}, (None, "rejected")),
        ({"A": 200, "B": TimeoutError("lost")}, ("ID-A", "rejected")),
        ({"A": 200, "B": 400}, ("ID-A", "partial")),
    ],
)
def test_approved_basket_with_a_lost_reply_is_not_marked_nothing_placed(monkeypatch, replies, expected):
    import services.basket_order_service as basket

    order_data = {
        "strategy": "s",
        "orders": [{"symbol": s, "exchange": "NFO", "action": "BUY", "quantity": "1"} for s in replies],
    }
    updates = _configure_execution(monkeypatch, "basketorder", order_data, "zerodha")
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket, "import_broker_module", lambda broker: _fake_broker(replies))
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)

    execution_service.execute_approved_order(42)

    assert updates == [(42, *expected)]


@pytest.mark.parametrize("broker", ["dhan", "zerodha"])
def test_place_gtt_dispatch_tracks_trigger_for_pilot_brokers(monkeypatch, broker):
    order_data = {
        "strategy": "gtt-test",
        "trigger_type": "SINGLE",
        "symbol": "RELIANCE",
        "exchange": "NSE",
        "action": "BUY",
        "quantity": 1,
    }
    updates = _configure_execution(monkeypatch, "placegttorder", order_data, broker)

    def fake_place_gtt_order(**kwargs):
        assert kwargs == {
            "order_data": order_data,
            "api_key": "test-api-key",
            "auth_token": "test-auth-token",
            "broker": broker,
        }
        return True, {"status": "success", "trigger_id": "TRIGGER-1"}, 200

    monkeypatch.setattr(
        "services.place_gtt_order_service.place_gtt_order",
        fake_place_gtt_order,
    )

    success, response, status_code = execution_service.execute_approved_order(42)

    assert success is True
    assert status_code == 200
    assert response["broker_order_id"] == "TRIGGER-1"
    assert updates == [(42, "TRIGGER-1", "open")]


def test_place_gtt_preserves_capability_failure(monkeypatch):
    updates = _configure_execution(
        monkeypatch,
        "placegttorder",
        {"trigger_type": "SINGLE", "symbol": "RELIANCE"},
        "unsupported",
    )
    monkeypatch.setattr(
        "services.place_gtt_order_service.place_gtt_order",
        lambda **kwargs: (
            False,
            {
                "status": "error",
                "message": "GTT orders are not supported for broker 'unsupported' yet",
            },
            501,
        ),
    )

    success, response, status_code = execution_service.execute_approved_order(42)

    assert success is False
    assert status_code == 501
    assert "not supported" in response["message"]
    assert updates == [(42, None, "rejected")]


def test_dhan_created_response_is_a_successful_gtt(monkeypatch):
    import services.place_gtt_order_service as gtt_service

    fake_response = SimpleNamespace(status=201)
    fake_broker_module = SimpleNamespace(
        place_gtt_order=lambda order_data, auth_token: (
            fake_response,
            {"orderId": "DHAN-TRIGGER"},
            "DHAN-TRIGGER",
        )
    )
    monkeypatch.setattr(gtt_service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(gtt_service, "import_broker_gtt_module", lambda broker: fake_broker_module)
    monkeypatch.setattr(gtt_service.bus, "publish", lambda event: None)

    success, response, status_code = gtt_service.place_gtt_order_with_auth(
        {
            "trigger_type": "SINGLE",
            "symbol": "RELIANCE",
            "exchange": "NSE",
            "trigger_price": 100,
        },
        "test-auth-token",
        "dhan",
        {"apikey": "test-api-key"},
    )

    assert success is True
    assert response == {"status": "success", "trigger_id": "DHAN-TRIGGER"}
    assert status_code == 200


def test_only_pilot_brokers_ship_gtt_modules():
    repository_root = Path(__file__).resolve().parents[1]
    brokers = {
        path.parent.parent.name for path in (repository_root / "broker").glob("*/api/gtt_api.py")
    }
    # Angel, Fyers and Upstox joined the Dhan and Zerodha pilot in 6d7f2552.
    # The set is exhaustive on purpose: a broker gaining a gtt_api module by
    # accident should fail here rather than silently start routing GTTs.
    # Rupeezy joined with its Vortex GTT API (single + OCO).
    # Pocketful joined with its event GTT API (single only; OCO is refused).
    assert brokers == {"angel", "dhan", "fyers", "indmoney", "pocketful", "rupeezy", "upstox", "zerodha"}


def test_queue_order_remains_successful_when_notification_fails(monkeypatch):
    monkeypatch.setattr(order_router_service, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(order_router_service, "verify_api_key", lambda api_key: "test-user")
    monkeypatch.setattr(order_router_service, "get_order_mode", lambda user_id: "semi_auto")
    monkeypatch.setattr(
        order_router_service,
        "create_pending_order",
        lambda user_id, api_type, order_data: 73,
    )
    monkeypatch.setattr(
        order_router_service,
        "emit_from_any_thread",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("socket unavailable")),
    )

    success, response, status_code = order_router_service.queue_order(
        "test-api-key",
        {"strategy": "test", "apikey": "test-api-key"},
        "placeorder",
    )

    assert success is True
    assert status_code == 200
    assert response["pending_order_id"] == 73


def test_action_center_parses_options_multiorder_summary():
    parsed = parse_pending_order(
        _pending_for_display(
            "optionsmultiorder",
            {
                "strategy": "iron-condor",
                "underlying": "NIFTY",
                "exchange": "NSE_INDEX",
                "legs": [
                    {"action": "BUY", "quantity": 50, "product": "NRML"},
                    {"action": "SELL", "quantity": 50, "product": "NRML"},
                ],
            },
        )
    )

    assert parsed["symbol"] == "NIFTY (2 legs)"
    assert parsed["action"] == "MULTI"
    assert parsed["quantity"] == 100
    assert parsed["product_type"] == "NRML"


def test_action_center_parses_gtt_summary():
    parsed = parse_pending_order(
        _pending_for_display(
            "placegttorder",
            {
                "strategy": "gtt-test",
                "trigger_type": "OCO",
                "symbol": "RELIANCE",
                "exchange": "NSE",
                "action": "SELL",
                "quantity": 1,
                "price": 100,
                "triggerprice_sl": 95,
                "triggerprice_tg": 110,
                "pricetype": "LIMIT",
                "product": "CNC",
            },
        )
    )

    assert parsed["symbol"] == "RELIANCE"
    assert parsed["action"] == "SELL"
    assert parsed["trigger_price"] == "95 / 110"
    assert parsed["product_type"] == "CNC"


def test_approving_a_part_placed_basket_says_what_was_not_placed(monkeypatch):
    """BUY2 is refused, so the SELL is held back: neither approval may read as success."""
    from flask import Flask

    import blueprints.orders as orders
    import database.action_center_db as action_center_db
    import extensions
    import services.basket_order_service as basket

    legs = [
        {"symbol": symbol, "exchange": "NFO", "action": action, "quantity": "65",
         "product": "NRML", "pricetype": "MARKET"}
        for symbol, action in (("BUY1", "BUY"), ("BUY2", "BUY"), ("SHORT", "SELL"))
    ]
    order_data = {"strategy": "s", "apikey": "test-api-key", "orders": legs}
    monkeypatch.setattr(action_center_db, "find_earlier_twin", lambda order: None)  # fake rows
    _configure_execution(monkeypatch, "basketorder", order_data, "zerodha")
    kept = []
    monkeypatch.setattr(
        execution_service,
        "update_broker_status",
        lambda *args, **kwargs: kept.append(kwargs.get("not_placed")),
    )

    def place(order, auth):
        if order["symbol"] == "BUY2":
            return SimpleNamespace(status=400), {"status": "error", "message": "RMS: margin"}, None
        return SimpleNamespace(status=200), {"status": "success"}, "id1"

    for module in (execution_service, basket):
        monkeypatch.setattr(module, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(
        basket, "import_broker_module", lambda name: SimpleNamespace(place_order_api=place)
    )
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    monkeypatch.setattr(extensions.socketio, "emit", lambda *a, **k: None)
    monkeypatch.setattr(orders, "expire_if_due", lambda *a: None)
    monkeypatch.setattr(action_center_db, "approve_pending_order", lambda *a: True)
    monkeypatch.setattr(
        action_center_db,
        "get_pending_orders",
        lambda user, status=None: [_pending_for_display("basketorder", order_data)],
    )

    app = Flask(__name__)
    app.secret_key = "test"
    for route, args in (
        (orders.approve_pending_order_route, (42,)),
        (orders.approve_all_pending_orders, ()),
    ):
        with app.test_request_context(method="POST"):
            orders.session["user"] = "test-user"
            response = inspect.unwrap(route)(*args)
        body = (response[0] if isinstance(response, tuple) else response).get_json()

        assert body["status"] == "warning", body
        assert "BUY2: not placed (RMS: margin)" in body["message"]
        assert "SHORT: not sent (Not sent" in body["message"]
    assert "BUY2: not placed (RMS: margin)" in kept[0]


def test_a_direct_part_placed_basket_toast_names_the_leg_and_reason(monkeypatch):
    from subscribers import socketio_subscriber

    sent = []
    monkeypatch.setattr(socketio_subscriber.socketio, "emit", lambda *args: sent.append(args))

    socketio_subscriber.on_basket_completed(
        SimpleNamespace(
            mode="live",
            strategy="s",
            results=[{"symbol": "SHORT", "status": "error", "message": "RMS: margin"}],
            successful=0,
            total=1,
        )
    )

    assert sent[0][1]["not_placed"] == "SHORT: not placed (RMS: margin)"
    assert (sent[0][1]["successful"], sent[0][1]["total"]) == (0, 1)


@pytest.mark.parametrize(
    "word, ok", [("rejected", False), ("cancelled", False), ("complete", True), ("open", True)]
)
def test_an_order_the_broker_then_rejects_is_not_reported_as_placed(monkeypatch, word, ok):
    """Both order-status replies (live book and sandbox) name the status ``order_status``."""
    order_data = {"strategy": "s", "symbol": "SBIN", "exchange": "NSE", "action": "BUY"}
    updates = _configure_execution(monkeypatch, "placeorder", order_data, "zerodha")
    monkeypatch.setattr(
        order_router_service,
        "place_order",
        lambda **kwargs: (True, {"status": "success", "orderid": "OID-1"}, 200),
        raising=False,
    )
    monkeypatch.setitem(
        sys.modules,
        "services.place_order_service",
        SimpleNamespace(
            place_order=lambda **kwargs: (True, {"status": "success", "orderid": "OID-1"}, 200)
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "services.orderstatus_service",
        SimpleNamespace(
            get_order_status=lambda **kwargs: (True, {"data": {"order_status": word}}, 200)
        ),
    )

    success, response, _ = execution_service.execute_approved_order(1)

    assert updates == [(1, "OID-1", word)]
    assert success is ok
    assert response["status"] == ("success" if ok else "error")


@pytest.mark.parametrize(
    "answer, kept",
    [
        ((False, {"message": UNANSWERED_ORDER_MESSAGE}, 500), True),
        (TimeoutError("no answer"), True),
        ((False, {"message": "Insufficient funds"}, 400), False),
    ],
    ids=["no answer", "raised", "refused"],
)
def test_an_approval_with_no_clear_answer_says_so_on_its_row(monkeypatch, answer, kept):
    order_data = {"strategy": "s", "symbol": "SBIN", "exchange": "NSE", "action": "SELL"}
    _configure_execution(monkeypatch, "placeorder", order_data, "zerodha")
    said = []
    monkeypatch.setattr(
        execution_service,
        "update_broker_status",
        lambda *_args, not_placed=None: said.append(not_placed),
    )
    monkeypatch.setattr(execution_service, "find_sent_twin", lambda _order: None)

    def place_order(**_kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setitem(
        sys.modules, "services.place_order_service", SimpleNamespace(place_order=place_order)
    )

    execution_service.execute_approved_order(42)

    assert [str(text or "").startswith("Outcome unknown") for text in said] == [kept]
