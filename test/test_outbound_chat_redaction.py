"""Every message OpenAlgo pushes to a chat app has its credentials masked where it is sent.

Fake senders and made-up secrets only: nothing here reaches Telegram, WhatsApp, Slack or Discord.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

SECRET = "SENTINELkey0123456789"
ERROR = f"Request failed: 401 for url https://api.example.com/q?api_key={SECRET} (NIFTY)"


class Sender:
    """An httpx client that records what it was asked to post."""

    def __init__(self):
        self.sent = []

    def post(self, url, **request):
        self.sent.append(request)
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True}, text="")

    request = lambda self, method, url, **request: self.post(url, **request)  # noqa: E731


def assert_masked(sender, sends):
    said = json.dumps(sender.sent, default=str)
    assert len(sender.sent) == sends and SECRET not in said
    assert "REDACTED" in said and "NIFTY" in said


def test_telegram_agent_replies_and_captions(monkeypatch, tmp_path):
    from services.agent import telegram_chat

    sender = Sender()
    messenger = telegram_chat.TelegramMessenger("1", sender)
    monkeypatch.setattr(messenger, "_address", lambda method, what: "https://fake/" + method)
    messenger.say(ERROR)
    path = tmp_path / "a.png"
    path.write_bytes(b"x")
    assert messenger._upload(
        "sendPhoto", "photo", SimpleNamespace(alt=ERROR, path=path, mime="image/png")
    )
    assert_masked(sender, 2)


def test_telegram_alerts_and_queued_resends(monkeypatch):
    from services import telegram_alert_service as module

    sender = Sender()
    monkeypatch.setattr(module, "_http_client", sender)
    monkeypatch.setattr(module.telegram_alert_service, "_get_bot_token", lambda: "fake")
    monkeypatch.setattr(module.telegram_alert_service, "is_bot_active", lambda: True)
    queued = [{"id": 1, "telegram_id": 1, "created_at": module.datetime.utcnow(), "message": ERROR}]
    monkeypatch.setattr(module, "get_pending_notifications", lambda: queued)
    monkeypatch.setattr(module, "mark_notification_sent", lambda *a: None)
    assert module.telegram_alert_service.send_alert_sync(1, ERROR)
    assert_masked(sender, 2)


def test_telegram_bot_command_replies(monkeypatch):
    from telegram.request import HTTPXRequest

    from services.telegram_bot_service import TelegramBotService

    sender = Sender()

    async def do_request(self, url, method, request_data=None, **timeouts):
        sender.post(url, json=request_data.parameters)
        message = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}}
        return 200, json.dumps({"ok": True, "result": message}).encode()

    monkeypatch.setattr(HTTPXRequest, "do_request", do_request)
    service = TelegramBotService()
    service.bot_token = "1:fake"
    bot = service._build_application().bot
    asyncio.run(bot.send_message(chat_id=1, text=ERROR))
    asyncio.run(bot.edit_message_text(text=ERROR, chat_id=1, message_id=1))
    assert_masked(sender, 2)


def test_slack_messages_and_slash_replies(monkeypatch):
    from services.agent import slack_chat

    sender = Sender()
    block = {"type": "section", "text": {"type": "mrkdwn", "text": ERROR}}
    button = {"type": "button", "value": "approve:token=keep-me"}
    api = slack_chat.SlackApi("fake", sender)
    api.call("chat.postMessage", {"channel": "C", "text": ERROR, "blocks": [block, button]})
    monkeypatch.setattr(slack_chat, "_connection_active", lambda: True)
    monkeypatch.setattr(slack_chat, "_shared_client", lambda: sender)
    assert slack_chat._respond(slack_chat.RESPONSE_HOST + "x", ERROR)
    assert_masked(sender, 2)
    assert sender.sent[0]["json"]["blocks"][1] == button


def test_discord_messages_and_interaction_answers(monkeypatch):
    from services.agent import discord_chat

    sender = Sender()
    monkeypatch.setattr(discord_chat, "_connection_active", lambda: True)
    monkeypatch.setattr(discord_chat, "_shared_client", lambda: sender)
    monkeypatch.setattr(discord_chat.DiscordMessenger, "_token", "fake")
    discord_chat.DiscordMessenger("C", sender).say(ERROR)
    assert discord_chat._answer("https://fake", "POST", {"type": 4, "data": {"content": ERROR}})
    assert_masked(sender, 2)


def test_alert_webhooks(monkeypatch):
    from services.alerts.channels.discord import DiscordChannel
    from services.alerts.channels.slack import SlackChannel
    from utils import httpx_client

    sender = Sender()
    monkeypatch.setattr(httpx_client, "get_httpx_client", lambda: sender)
    for channel in (SlackChannel(), DiscordChannel()):
        channel.post("https://fake", ERROR)
    assert_masked(sender, 2)


def test_whatsapp_sends_and_their_echo(monkeypatch):
    from services.whatsapp_bot_service import WhatsAppBotService

    sent = []
    service = WhatsAppBotService()
    service._wa = SimpleNamespace(send=lambda jid, text="", **media: sent.append((text, media)))
    monkeypatch.setattr(service, "_resolve_recipients", lambda to: ["1@s.whatsapp.net"])
    service._send_on_bot_thread(None, ERROR)
    service._send_on_bot_thread(None, image="a.png", caption=ERROR)
    assert len(sent) == 2 and SECRET not in str(sent) and "REDACTED" in str(sent)
    # The echo of a send is recognised by the words that went out.
    assert service._sent.came_back(sent[0][0])


@pytest.mark.parametrize(
    "words",
    [
        "Your pairing code is 4F7K-2MQ9. Send /pair 4F7K-2MQ9 to link.",
        "BUY 75 NIFTY 24500 CE at 112.50, order 250101000123456 is complete.",
    ],
)
def test_ordinary_words_are_left_alone(words):
    from utils.logging import redact_outbound

    assert redact_outbound({"text": words}) == {"text": words}
