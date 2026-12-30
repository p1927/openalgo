"""MIS square-off and the MIS order block follow the broker's own clock (the replay clock under stock_simulator)."""

from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from sandbox import squareoff_manager as so

IST = ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize("sim_time, due", [((10, 0), False), ((15, 16), True)])
def test_square_off_reads_the_replay_clock(monkeypatch, sim_time, due):
    now = datetime(2026, 3, 2, *sim_time, tzinfo=IST)
    monkeypatch.setattr(so, "expiry_reference_now", lambda *a: now)
    status = so.SquareOffManager().get_square_off_status()["NFO"]
    assert status["current_time"] == now.strftime("%H:%M")
    assert status["is_past_square_off"] is due


def test_square_off_closes_only_when_the_replay_clock_is_past(monkeypatch):
    position = SimpleNamespace(id=1, exchange="NFO", symbol="X", user_id="u", product="MIS", quantity=1)
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(all=lambda: [position]))
    monkeypatch.setattr(so, "SandboxPositions", SimpleNamespace(
        query=SimpleNamespace(filter_by=lambda **k: query), quantity=0))
    monkeypatch.setattr("sandbox.position_manager.cleanup_expired_contracts", lambda: None)
    som = so.SquareOffManager()
    monkeypatch.setattr(som, "_cancel_lapsed_orders", lambda t: 0)
    monkeypatch.setattr(som, "_cancel_expired_contract_orders", lambda: 0)
    closed = []
    monkeypatch.setattr(som, "_square_off_positions", closed.extend)

    monkeypatch.setattr(so, "expiry_reference_now", lambda *a: datetime(2026, 3, 2, 10, 0, tzinfo=IST))
    som.check_and_square_off()
    assert closed == []
    monkeypatch.setattr(so, "expiry_reference_now", lambda *a: datetime(2026, 3, 2, 15, 20, tzinfo=IST))
    som.check_and_square_off()
    assert closed == [position]


def test_square_off_window_passed_between_two_checks_still_closes(monkeypatch):
    # above 15x the 15:15-15:30 window fits between two checks: the next one is already on the next sim morning
    position = SimpleNamespace(id=1, exchange="NFO", symbol="X", user_id="u", product="MIS", quantity=1)
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(all=lambda: [position]))
    monkeypatch.setattr(so, "SandboxPositions", SimpleNamespace(
        query=SimpleNamespace(filter_by=lambda **k: query), quantity=0))
    monkeypatch.setattr("sandbox.position_manager.cleanup_expired_contracts", lambda: None)
    som = so.SquareOffManager()
    monkeypatch.setattr(som, "_cancel_lapsed_orders", lambda t: 0)
    monkeypatch.setattr(som, "_cancel_expired_contract_orders", lambda: 0)
    closed = []
    monkeypatch.setattr(som, "_square_off_positions", closed.extend)

    for day, hour in ((2, 14), (3, 10)):
        monkeypatch.setattr(so, "expiry_reference_now", lambda *a, d=day, h=hour: datetime(2026, 3, d, h, 0, tzinfo=IST))
        som.check_and_square_off()
    assert closed == [position]
    som.check_and_square_off()  # the new day's own positions wait for its 15:15
    assert closed == [position]


def test_a_stuck_close_does_not_square_off_later_positions_early(monkeypatch):
    stuck, new = (
        SimpleNamespace(id=i, exchange="NFO", symbol=str(i), user_id="u", product="MIS", quantity=1) for i in (1, 2)
    )
    held = [stuck]
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(all=lambda: list(held)))
    monkeypatch.setattr(so, "SandboxPositions", SimpleNamespace(
        query=SimpleNamespace(filter_by=lambda **k: query), quantity=0))
    monkeypatch.setattr("sandbox.position_manager.cleanup_expired_contracts", lambda: None)
    som = so.SquareOffManager()
    monkeypatch.setattr(som, "_cancel_lapsed_orders", lambda t: 0)
    monkeypatch.setattr(som, "_cancel_expired_contract_orders", lambda: 0)
    tried = []
    monkeypatch.setattr(som, "_square_off_positions", lambda ps: tried.append([p.id for p in ps]) or {1} & set(tried[-1]))

    for day, hour in ((2, 14), (3, 10), (3, 11)):  # day 2's window is missed, and position 1 never closes
        if hour == 11:
            held.append(new)  # opened on day 3, before its 15:15
        monkeypatch.setattr(so, "expiry_reference_now", lambda *a, d=day, h=hour: datetime(2026, 3, d, h, 0, tzinfo=IST))
        som.check_and_square_off()
    assert tried == [[1], [1]]  # the stuck one is retried; the new one is left alone


@pytest.mark.parametrize("last_fill, due", [(datetime(2026, 3, 2, 14, 45), True), (datetime(2026, 3, 3, 9, 30), False)])
def test_a_replay_position_of_an_earlier_day_is_due_after_a_restart(monkeypatch, last_fill, due):
    """A new process never saw the earlier day's 15:15: the position's last fill says it was missed."""
    position = SimpleNamespace(
        id=1, exchange="NFO", symbol="X", user_id="u", product="MIS", quantity=1, replay_run_id="run-1"
    )
    query = SimpleNamespace(filter=lambda *a: SimpleNamespace(all=lambda: [position]))
    monkeypatch.setattr(so, "SandboxPositions", SimpleNamespace(
        query=SimpleNamespace(filter_by=lambda **k: query), quantity=0))
    monkeypatch.setattr("sandbox.replay_pass.end_previous_pass", lambda: "run-1")
    monkeypatch.setattr("sandbox.position_manager.cleanup_expired_contracts", lambda: None)
    monkeypatch.setattr(so, "last_fill_at", lambda p: last_fill)
    monkeypatch.setattr(so, "resting_market_orders", lambda *a: [])
    monkeypatch.setattr(so, "expiry_reference_now", lambda *a: datetime(2026, 3, 3, 10, 0, tzinfo=IST))
    som = so.SquareOffManager()
    monkeypatch.setattr(som, "_cancel_lapsed_orders", lambda t: 0)
    monkeypatch.setattr(som, "_cancel_expired_contract_orders", lambda: 0)
    closed = []
    monkeypatch.setattr(som, "_square_off_positions", closed.extend)

    som.check_and_square_off()

    assert closed == ([position] if due else [])
