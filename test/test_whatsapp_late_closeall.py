"""A /closeall delivered long after it was sent is not run."""

import subprocess
import sys
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text, update

from database import settings_db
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
def _no_switch():
    """A settings store that has never recorded a switch."""
    settings_db.init_db()
    with settings_db.engine.begin() as conn:
        conn.execute(update(settings_db.Settings).values(analyze_mode_changed_at=None))
    yield
    settings_db.set_analyze_mode(True)


def test_a_closeall_sent_before_the_mode_was_switched_is_refused() -> None:
    sent_at = int(time.time() - 60)
    settings_db.set_analyze_mode(False)

    closed, replies = _run(sent_at)

    assert closed == []
    assert "switched" in replies[0]


def test_the_switch_is_still_known_after_a_restart() -> None:
    sent_at = int(time.time() - 60)
    subprocess.run(  # the switch is made by another process: nothing of it is in this one's memory
        [sys.executable, "-c", "from database import settings_db as s; s.set_analyze_mode(False)"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=60,
    )

    closed, replies = _run(sent_at)

    assert closed == []
    assert "switched" in replies[0]


def test_a_closeall_sent_after_the_switch_runs(monkeypatch) -> None:
    monkeypatch.setattr(bot, "log_command", lambda *args: None)
    settings_db.set_analyze_mode(False)

    assert _run(int(time.time()) + 1) == ([True], [])


def test_a_closeall_is_refused_when_the_switch_time_cannot_be_read(monkeypatch) -> None:
    def unreadable():
        raise OSError("disk")

    monkeypatch.setattr(bot, "mode_switched_at", unreadable)

    closed, replies = _run(int(time.time() - 60))

    assert closed == []
    assert "could not read when" in replies[0]


def test_an_existing_settings_table_gains_the_column(tmp_path, monkeypatch) -> None:
    engine = create_engine(f"sqlite:///{tmp_path}/old.db")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE settings (id INTEGER PRIMARY KEY, analyze_mode BOOLEAN)"))
        conn.execute(text("INSERT INTO settings (analyze_mode) VALUES (0)"))
    monkeypatch.setattr(settings_db, "engine", engine)

    assert settings_db.ensure_mode_switch_column() is True
    assert settings_db.ensure_mode_switch_column() is False
    assert settings_db.mode_switched_at() == 0.0
