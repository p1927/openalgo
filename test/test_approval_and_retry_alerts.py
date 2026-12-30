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
        patch.object(service, "is_bot_active", return_value=True),
        patch.object(telegram._http_client, "post", side_effect=lambda _u, json: sent.append(json["text"]) or _Reply()),
        patch.object(telegram, "get_pending_notifications", return_value=queued),
        patch.object(telegram, "mark_notification_sent", side_effect=lambda i, ok, err=None: marked.append((i, ok))),
    ):
        assert service.send_alert_sync(5, "now") is True

    assert sent == ["now", "recent"] and marked == [(1, True), (2, False)]


class _Down:
    status_code, text = 502, "bad gateway"


def _queue():
    """An in-memory notification_queue standing for the table."""
    rows: list[dict] = []

    def add(telegram_id, message, priority=5):
        rows.append({"id": len(rows) + 1, "telegram_id": telegram_id, "message": message, "priority": priority,
                     "created_at": datetime.utcnow(), "status": "pending"})
        return True

    def mark(i, ok, err=None):
        rows[i - 1]["status"] = "sent" if ok else "failed"

    return rows, (
        patch.object(telegram, "add_notification", add),
        patch.object(telegram, "mark_notification_sent", mark),
        patch.object(telegram, "get_pending_notifications", lambda: [r for r in rows if r["status"] == "pending"]),
    )


def test_a_critical_alert_is_saved_before_it_is_sent_and_retried_until_it_arrives():
    """Telegram down, a bad token or a restart mid-send: a needs-you alert waited for some later alert, or was gone."""
    rows, patches = _queue()
    service = telegram.telegram_alert_service
    replies, scheduled = [_Down()], []
    with (
        patches[0], patches[1], patches[2],
        patch.object(service, "_get_bot_token", return_value="t"),
        patch.object(service, "is_bot_active", return_value=True),
        patch.object(service, "_schedule_retry", lambda: scheduled.append(True)),
        patch.object(telegram._http_client, "post", side_effect=lambda _u, json: replies[0]),
    ):
        service.keep_and_send(5, "*Trade*\nstop did not run")
        assert [r["status"] for r in rows] == ["pending"] and rows[0]["priority"] == 9 and scheduled
        rows[0]["created_at"] -= timedelta(hours=5)  # an order alert would have expired
        replies[0] = _Reply()
        service.retry_queued()
    assert rows[0]["status"] == "sent"


def test_a_stopped_bot_keeps_queued_alerts_and_sends_none():
    rows, patches = _queue()
    service = telegram.telegram_alert_service
    scheduled, posted = [], []
    with (
        patches[0], patches[1], patches[2],
        patch.object(service, "_get_bot_token", return_value="t"),
        patch.object(service, "is_bot_active", return_value=False),
        patch.object(service, "_schedule_retry", lambda: scheduled.append(True)),
        patch.object(telegram._http_client, "post", side_effect=lambda _u, json: posted.append(json)),
    ):
        service.keep_and_send(5, "*Trade*\nstop did not run")
    assert not posted and [r["status"] for r in rows] == ["pending"] and scheduled


def test_a_retry_timer_is_set_while_anything_is_still_queued():
    rows, patches = _queue()
    service = telegram.telegram_alert_service
    scheduled = []
    with (
        patches[0], patches[1], patches[2],
        patch.object(service, "_get_bot_token", return_value="t"),
        patch.object(service, "is_bot_active", return_value=True),
        patch.object(service, "_schedule_retry", lambda: scheduled.append(True)),
        patch.object(telegram._http_client, "post", side_effect=lambda _u, json: _Down()),
    ):
        service.send_alert_sync(5, "order filled")
        scheduled.clear()
        service.retry_queued()
    assert [r["status"] for r in rows] == ["pending"] and scheduled


def test_a_message_telegram_refuses_does_not_hold_back_the_alerts_behind_it():
    """A 400 (too long, say) is refused every time: stopping the drain on it held every later alert for a day."""
    rows, patches = _queue()
    service = telegram.telegram_alert_service

    class _Refused:
        status_code, text = 400, "Bad Request: message is too long"

    with (
        patches[0], patches[1], patches[2],
        patch.object(service, "_get_bot_token", return_value="t"),
        patch.object(service, "is_bot_active", return_value=True),
        patch.object(service, "_schedule_retry", lambda: None),
        patch.object(telegram._http_client, "post",
                     side_effect=lambda _u, json: _Refused() if json["text"] == "too long" else _Reply()),
    ):
        service.keep_and_send(5, "too long")
        service.keep_and_send(5, "stop did not run")
    assert [r["status"] for r in rows] == ["pending", "sent"]
