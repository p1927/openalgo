"""The engine's long-lived threads release their database session after each pass.

A sandbox reset frees row ids from another thread. A session kept across passes can still hold the
old row under such an id, and the next flush then fails ('NoneType' object has no '__dict__')."""

import time

from database.sandbox_db import SandboxOrders, db_session
from sandbox import execution_engine, execution_thread
from sandbox import websocket_execution_engine as ws


def _use_session(*_):
    SandboxOrders.query.first()


def test_the_polling_thread_releases_its_session(monkeypatch):
    thread = execution_thread.ExecutionEngineThread()

    def one_pass(_self):
        _use_session()
        thread.stop()

    monkeypatch.setattr(
        execution_engine.ExecutionEngine, "check_and_execute_pending_orders", one_pass
    )
    thread.check_interval = 0
    thread.run()  # in this thread, so its session registry can be read
    assert not db_session.registry.has()


def test_the_fallback_thread_releases_its_session(monkeypatch):
    engine = ws.WebSocketExecutionEngine()
    engine._running = True
    held = []

    def one_pass():
        if held:  # the second pass sees what the first one left in this thread
            engine._fallback_running = False
        held.append(db_session.registry.has())
        _use_session()

    monkeypatch.setattr(execution_engine, "run_execution_engine_once", one_pass)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr("database.sandbox_db.get_config", lambda *a: "1")
    engine._start_fallback()
    engine._fallback_thread.join(timeout=10)
    assert held == [False, False]
