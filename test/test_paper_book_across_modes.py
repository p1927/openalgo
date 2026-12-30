"""A switch to Live over an open paper book: the sandbox keeps filling and squaring off what paper has
open, and the switch says it, because the next exit from outside goes to the Live account."""

from decimal import Decimal

import pytest
from test_gthread_sandbox_support import prepare_databases, release_sessions, reset_user

from database import strategy_module_db as store
from database.sandbox_db import SandboxGTT, SandboxOrders, SandboxPositions, db_session
from events.agent_events import NeedsYouEvent
from services import analyzer_service

USER = "paper_left"


@pytest.fixture(autouse=True)
def platform(monkeypatch):
    """An empty paper book and no run; yields what the sandbox engines and alert channels saw."""
    import sandbox.execution_thread as execution_thread
    import sandbox.squareoff_thread as squareoff_thread
    from database import agent_db

    prepare_databases()
    reset_user(USER)
    store.init_db()
    for model in (SandboxOrders, SandboxPositions, SandboxGTT):
        model.query.delete()
    db_session.commit()
    store.SmStrategyRun.query.delete()
    store.db_session.commit()
    seen = {"engine": [], "heard": []}

    def record(name, answer=None):
        return lambda *a, **k: (seen["engine"].append(name), answer)[1]

    monkeypatch.setattr(execution_thread, "start_execution_engine", record("start", (True, "")))
    monkeypatch.setattr(execution_thread, "stop_execution_engine", record("stop", (True, "")))
    monkeypatch.setattr(squareoff_thread, "start_squareoff_scheduler", record("start"))
    monkeypatch.setattr(squareoff_thread, "stop_squareoff_scheduler", record("stop"))
    monkeypatch.setattr(agent_db, "any_paper_bot", lambda: False)
    monkeypatch.setattr(analyzer_service.bus, "publish", seen["heard"].append)
    yield seen
    # the database outlives this file: a position left here is squared off by later tests
    for model in (SandboxOrders, SandboxPositions, SandboxGTT):
        model.query.delete()
    db_session.commit()
    release_sessions()


def _hold(symbol="SBIN", quantity=10):
    db_session.add(
        SandboxPositions(
            user_id=USER, symbol=symbol, exchange="NSE", product="MIS",
            quantity=quantity, average_price=Decimal("100"),
        )
    )  # fmt: skip
    db_session.commit()


def _switch_off():
    analyzer_service._reconcile_sandbox(False, with_scheduler=True, catchup=False)


def test_an_open_paper_position_keeps_the_sandbox_running(platform):
    _hold()
    _switch_off()
    assert platform["engine"] == []


def test_an_open_sandbox_strategy_run_keeps_the_sandbox_running(platform):
    store.create_run(strategy_id=930001, mode="sandbox", broker="sandbox")
    _switch_off()
    assert platform["engine"] == []


def test_a_flat_paper_book_stops_it(platform):
    _hold(quantity=0)
    store.create_run(strategy_id=930002, mode="live", broker="fake")
    _switch_off()
    assert platform["engine"] == ["stop", "stop"]


def test_a_sandbox_run_opened_in_live_mode_starts_the_sandbox(platform, monkeypatch):
    monkeypatch.setattr(analyzer_service, "read_analyze_mode", lambda: False)
    analyzer_service.run_sandbox_for_run("live")
    assert platform["engine"] == []
    analyzer_service.run_sandbox_for_run("sandbox")
    assert platform["engine"] == ["start", "start"]


def test_a_reset_in_live_mode_restarts_the_engines_paper_still_needs(platform, monkeypatch):
    from blueprints.sandbox import _resume_sandbox_engines
    from database import settings_db

    monkeypatch.setattr(settings_db, "get_analyze_mode", lambda: False)
    store.create_run(strategy_id=930003, mode="sandbox", broker="sandbox")
    _resume_sandbox_engines({"engine": True, "scheduler": True})
    assert platform["engine"] == ["start", "start"]


def test_the_switch_to_live_names_what_stays_on_paper(platform):
    _hold()
    warning = analyzer_service.warn_left_behind(True, False)
    assert "SBIN" in warning and "Live account" in warning
    (alert,) = [event for event in platform["heard"] if isinstance(event, NeedsYouEvent)]
    assert alert.text == warning


def test_an_unreadable_paper_book_is_said_and_keeps_the_sandbox(platform, monkeypatch):
    from database import sandbox_db

    def broken():
        raise RuntimeError("database is locked")

    monkeypatch.setattr(sandbox_db, "open_paper_book", broken)
    assert "could not be read" in analyzer_service.warn_left_behind(True, False)
    _switch_off()
    assert platform["engine"] == []


def test_a_flat_paper_book_and_a_repeat_say_nothing(platform):
    assert analyzer_service.warn_left_behind(True, False) is None
    _hold()
    assert analyzer_service.warn_left_behind(False, False) is None  # already Live
