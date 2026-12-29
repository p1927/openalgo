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
