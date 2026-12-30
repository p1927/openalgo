"""A /closeall delivered long after it was sent is not run."""

import time

import pytest

from services import whatsapp_bot_service as bot


def _run(sent_at):
    service = bot.WhatsAppBotService.__new__(bot.WhatsAppBotService)
    replies: list[str] = []
    closed: list[bool] = []
    service.send_sync = lambda chat, text: replies.append(text)
    service._cmd_closeall = lambda *args: closed.append(True)
    service._dispatch_command(None, "chat", "sender", "/closeall", sent_at)
    return closed, replies


@pytest.mark.parametrize("unit", [1, 1000])
def test_a_recent_closeall_runs(monkeypatch, unit) -> None:
    monkeypatch.setattr(bot, "log_command", lambda *args: None)

    assert _run(int(time.time() - 60) * unit) == ([True], [])


@pytest.mark.parametrize("unit", [1, 1000])
def test_a_late_closeall_is_refused_and_says_so(unit) -> None:
    closed, replies = _run(int(time.time() - 3600) * unit)

    assert closed == []
    assert "60 minutes after you sent it" in replies[0]


def test_a_closeall_with_no_send_time_is_refused() -> None:
    closed, replies = _run(None)

    assert closed == []
    assert "did not say when" in replies[0]


@pytest.fixture(autouse=True)
def _no_switch(monkeypatch):
    monkeypatch.setattr(bot, "_mode_set_at", 0.0)


def test_a_closeall_sent_before_the_mode_was_switched_is_refused(monkeypatch) -> None:
    from database import settings_db

    sent_at = int(time.time() - 60)
    assert bot._note_mode_set in settings_db._mode_listeners
    bot._note_mode_set()

    closed, replies = _run(sent_at)

    assert closed == []
    assert "switched" in replies[0]


def test_a_closeall_sent_after_the_switch_runs(monkeypatch) -> None:
    monkeypatch.setattr(bot, "log_command", lambda *args: None)
    monkeypatch.setattr(bot, "_mode_set_at", time.time() - 120)

    assert _run(int(time.time() - 60)) == ([True], [])
