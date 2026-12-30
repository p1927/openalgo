"""A chat close-all says which mode's positions it closes: Analyze (sandbox) or Live."""

from __future__ import annotations

import asyncio
import types

import pytest

import database.settings_db as settings_db
import services.telegram_bot_service as tg
import services.whatsapp_bot_service as wa


@pytest.mark.parametrize(("analyze", "label"), [(True, "Analyze (sandbox) mode"), (False, "Live mode")])
def test_whatsapp_closeall_names_the_mode(monkeypatch, analyze, label):
    bot, said = wa.WhatsAppBotService.__new__(wa.WhatsAppBotService), []
    client = types.SimpleNamespace(closeposition=lambda: {"status": "success"})
    monkeypatch.setattr(bot, "_sdk_client", lambda _j: (client, None))
    monkeypatch.setattr(bot, "send_sync", lambda _c, text: said.append(text))
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: analyze)

    bot._cmd_closeall(None, None, "chat", "jid", [])

    assert said[0].startswith(f"Close-all response ({label}):")


def test_whatsapp_closeall_across_a_switch_names_no_mode(monkeypatch):
    bot, said = wa.WhatsAppBotService.__new__(wa.WhatsAppBotService), []
    modes = iter([True, False])
    client = types.SimpleNamespace(closeposition=lambda: {"status": "success"})
    monkeypatch.setattr(bot, "_sdk_client", lambda _j: (client, None))
    monkeypatch.setattr(bot, "send_sync", lambda _c, text: said.append(text))
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: next(modes))

    bot._cmd_closeall(None, None, "chat", "jid", [])

    assert said[0].startswith("Close-all response (mode unknown: check OpenAlgo):")


@pytest.mark.parametrize(("analyze", "label"), [(True, "Analyze (sandbox) mode"), (False, "Live mode")])
def test_telegram_closeall_confirmation_names_the_mode(monkeypatch, analyze, label):
    asked: list[str] = []

    async def reply_text(text, **_kwargs):
        asked.append(text)

    update = types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=1),
        effective_chat=types.SimpleNamespace(id=2),
        message=types.SimpleNamespace(reply_text=reply_text),
    )
    monkeypatch.setattr(tg, "get_telegram_user", lambda _id: {"telegram_id": 1})
    monkeypatch.setattr(tg, "log_command", lambda *_a, **_k: None)
    monkeypatch.setattr(tg, "_linked_owner", lambda _id: "trader")
    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: analyze)
    bot = tg.TelegramBotService.__new__(tg.TelegramBotService)

    asyncio.run(bot.cmd_closeall(update, types.SimpleNamespace(args=[])))

    assert label in asked[-1]
