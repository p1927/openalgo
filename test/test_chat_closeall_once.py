"""One chat close-all runs once: a second tap of its button, or the same message again, sends nothing."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from database import idempotency_db
from services import telegram_bot_service as tg
from services import whatsapp_bot_service as wa


@pytest.fixture(autouse=True)
def _keys():
    idempotency_db.init_db()
    with idempotency_db.Session() as session:
        session.query(idempotency_db.IdempotencyRecord).delete()
        session.commit()


@pytest.fixture
def telegram(monkeypatch):
    sent: list[str] = []
    said: list[str] = []
    bot = tg.TelegramBotService.__new__(tg.TelegramBotService)
    monkeypatch.setattr(tg, "_linked_owner", lambda user_id: "u")
    monkeypatch.setattr(tg, "get_telegram_user", lambda user_id: {"id": 1})
    monkeypatch.setattr(tg, "log_command", lambda *args: None)
    bot._get_sdk_client = lambda user_id: SimpleNamespace(
        closeposition=lambda: sent.append("close") or {"status": "error", "message": "refused"}
    )

    async def say(*args, **kwargs):
        said.append(kwargs.get("text") or (args[0] if args else ""))

    async def answer():
        pass

    def press(message_id: int, data: str = "confirm_closeall") -> None:
        query = SimpleNamespace(
            data=data,
            answer=answer,
            edit_message_text=say,
            from_user=SimpleNamespace(id=1),
            message=SimpleNamespace(chat=SimpleNamespace(id=5), message_id=message_id),
        )
        context = SimpleNamespace(bot=SimpleNamespace(send_message=say))
        asyncio.run(bot.button_callback(SimpleNamespace(callback_query=query), context))

    return press, sent, said


def test_a_close_all_button_pressed_twice_sends_once(telegram) -> None:
    press, sent, said = telegram

    press(9)
    press(9)

    assert sent == ["close"]
    assert "already pressed" in said[-1]


def test_a_new_close_all_message_runs_again(telegram) -> None:
    press, sent, _ = telegram

    press(9)
    press(10)  # the trader sent /closeall again

    assert sent == ["close", "close"]


def test_a_store_that_fails_never_blocks_a_close_all(telegram, monkeypatch) -> None:
    press, sent, _ = telegram

    def broken(*args):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(idempotency_db, "claim", broken)

    press(9)

    assert sent == ["close"]


def _whatsapp(monkeypatch) -> tuple[list[str], object]:
    taken: list[str] = []
    service = wa.WhatsAppBotService.__new__(wa.WhatsAppBotService)
    service._maybe_capture_own_jid = lambda sender: None
    service._sent = SimpleNamespace(came_back=lambda text: False)
    service._submit_command = lambda chat, sender, text, *sent: taken.append(text)
    monkeypatch.setattr(wa, "is_self_chat", lambda *args: False)

    def deliver(message_id: str) -> None:
        sent_at = int(time.time())
        event = ("message", True, "me", "chat", "/closeall", "me", False, sent_at, message_id)
        service._handle_inbound(None, event)

    return taken, deliver


def test_a_whatsapp_closeall_delivered_twice_runs_once(monkeypatch) -> None:
    taken, deliver = _whatsapp(monkeypatch)

    deliver("3EB0AAAA")
    deliver("3EB0AAAA")

    assert taken == ["/closeall"]


def test_a_second_whatsapp_closeall_runs(monkeypatch) -> None:
    taken, deliver = _whatsapp(monkeypatch)

    deliver("3EB0AAAA")
    deliver("3EB0BBBB")

    assert taken == ["/closeall", "/closeall"]
