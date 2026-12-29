"""A queued order pings the trader, and a Telegram alert that failed is not lost. Nothing is really sent."""

from datetime import datetime, timedelta
from unittest.mock import patch

from events.agent_events import NEEDS_YOU_TOPIC
from services import order_router_service as router
from services import telegram_alert_service as telegram

ORDER = {"apikey": "k", "strategy": "aa_nifty", "orders": [
    {"symbol": "NIFTY30DEC2624000CE", "action": "BUY", "quantity": 75}]}


def test_a_queued_order_raises_a_needs_you_ping():
    with (
        patch.object(router, "verify_api_key", return_value="trader"),
        patch.object(router, "create_pending_order", return_value=7),
        patch.object(router, "get_analyze_mode", return_value=False),
        patch.object(router, "emit_from_any_thread"),
        patch.object(router.bus, "publish") as publish,
    ):
        ok, _, _ = router.queue_order("k", ORDER, "basketorder")

    [event] = [c.args[0] for c in publish.call_args_list]
    assert ok and event.topic == NEEDS_YOU_TOPIC and event.username == "trader" and event.kind == "approval"
    assert event.bot == "aa_nifty" and "BUY 75 NIFTY30DEC2624000CE" in event.text and "#7" in event.subject


def test_a_failed_ping_does_not_fail_the_queued_order():
    with (
        patch.object(router, "verify_api_key", return_value="trader"),
        patch.object(router, "create_pending_order", return_value=7),
        patch.object(router, "get_analyze_mode", return_value=False),
        patch.object(router, "emit_from_any_thread"),
        patch.object(router.bus, "publish", side_effect=RuntimeError("bus full")),
    ):
        ok, response, _ = router.queue_order("k", ORDER, "basketorder")

    assert ok and response["pending_order_id"] == 7


class _Reply:
    status_code, text = 200, ""


def test_the_next_alert_that_gets_through_sends_the_recent_ones_that_failed():
    now = datetime.utcnow()
    queued = [
        {"id": 1, "telegram_id": 5, "message": "recent", "created_at": now - timedelta(minutes=5)},
        {"id": 2, "telegram_id": 5, "message": "stale", "created_at": now - timedelta(days=30)},
        {"id": 3, "telegram_id": 9, "message": "someone else", "created_at": now},
    ]
    sent, marked = [], []
    service = telegram.telegram_alert_service
    with (
        patch.object(service, "_get_bot_token", return_value="t"),
        patch.object(telegram._http_client, "post", side_effect=lambda _u, json: sent.append(json["text"]) or _Reply()),
        patch.object(telegram, "get_pending_notifications", return_value=queued),
        patch.object(telegram, "mark_notification_sent", side_effect=lambda i, ok, err=None: marked.append((i, ok))),
    ):
        assert service.send_alert_sync(5, "now") is True

    assert sent == ["now", "recent"] and marked == [(1, True), (2, False)]
