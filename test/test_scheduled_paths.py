"""Scheduled order paths walked with a fixed clock: one-time Flow runs, a late Chartink square-off,
and Python / OpenScript strategies whose scheduled stop never ran (server down, or the job missed).

No broker, no process: starts and stops are recorded by stand-ins.
"""

from datetime import datetime, timedelta

import pytest
import pytz

IST = pytz.timezone("Asia/Kolkata")
WEEK = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# -- Flow: "once" ------------------------------------------------------------


@pytest.fixture
def flow(monkeypatch):
    from services.flow_scheduler_service import FlowScheduler

    added = []

    class Scheduler:
        def add_job(self, func, trigger, **kwargs):
            added.append(trigger)

    scheduler = FlowScheduler()
    monkeypatch.setattr(FlowScheduler, "scheduler", property(lambda self: Scheduler()))
    monkeypatch.setattr(scheduler, "ensure_running", lambda: False)
    monkeypatch.setattr(scheduler, "remove_job", lambda job_id, strict=False: False)
    return scheduler, added


def test_once_fires_at_the_chosen_ist_time(flow):
    """The editor stores a date and a time; the run was made at midnight of the machine's zone."""
    scheduler, added = flow
    scheduler.add_workflow_job(1, "once", time_str="10:30", execute_at="2099-01-05")
    assert added[0].run_date == IST.localize(datetime(2099, 1, 5, 10, 30))


def test_once_with_a_time_in_execute_at_is_ist(flow):
    scheduler, added = flow
    scheduler.add_workflow_job(1, "once", time_str="09:15", execute_at="2099-01-05T11:45:00")
    assert added[0].run_date == IST.localize(datetime(2099, 1, 5, 11, 45))


def test_once_in_the_past_is_refused(flow):
    """A restart just after it fired rebuilt the job, and it could run a second time."""
    scheduler, added = flow
    just_fired = datetime.now(IST) - timedelta(seconds=20)
    with pytest.raises(ValueError, match="passed"):
        scheduler.add_workflow_job(1, "once", execute_at=just_fired.isoformat())
    assert not added


# -- Chartink square-off -------------------------------------------------------


def test_chartink_squareoff_is_not_dropped_for_a_late_wake(monkeypatch):
    """APScheduler's own grace is one second: a scheduler a moment late skipped the square-off."""
    from blueprints import chartink

    assert chartink._add_squareoff_job(987654, "15:15")
    try:
        assert chartink.scheduler.get_job("squareoff_987654").misfire_grace_time == 300
    finally:
        chartink.scheduler.remove_job("squareoff_987654")


# -- which stops were missed ----------------------------------------------------


@pytest.mark.parametrize(
    ("started", "now", "missed"),
    [
        ((5, 9, 15), (5, 15, 30), True),  # down over the stop, back the same day
        ((5, 9, 15), (6, 8, 0), True),  # back next morning
        ((5, 9, 15), (5, 15, 0), False),  # stop still ahead
        ((5, 15, 30), (5, 16, 0), False),  # started by hand after the stop
        ((2, 9, 15), (5, 9, 0), True),  # ran over the Friday stop, seen on Monday
        ((2, 15, 30), (5, 9, 0), False),  # no scheduled day's stop between (weekend)
    ],
)
def test_missed_stop(started, now, missed):
    from utils.schedule_window import missed_stop

    def at(value):
        return IST.localize(datetime(2026, 1, *value))  # 5 January 2026 is a Monday

    assert missed_stop(at(started), at(now), WEEK[:5], "15:15") is missed


# -- Python strategies ----------------------------------------------------------


@pytest.fixture
def ps(monkeypatch):
    from blueprints import python_strategy as module

    calls = {"started": [], "stopped": []}
    monkeypatch.setattr(module, "STRATEGY_CONFIGS", {})
    monkeypatch.setattr(module, "RUNNING_STRATEGIES", {})
    monkeypatch.setattr(module, "save_configs", lambda: True)
    monkeypatch.setattr(
        module, "check_master_contract_ready", lambda skip_on_startup=False: (True, "ok")
    )
    monkeypatch.setattr(
        module, "start_strategy_process", lambda sid: calls["started"].append(sid) or (True, "ok")
    )

    def stop(sid):  # as the real one: the record no longer says running
        calls["stopped"].append(sid)
        module.STRATEGY_CONFIGS[sid].update(is_running=False, pid=None)
        return True, "ok"

    monkeypatch.setattr(module, "stop_strategy_process", stop)
    monkeypatch.setattr(module, "get_market_status", lambda exchange: {"is_trading": True})
    return module, calls


def _strategy(started_ago: timedelta, stopped_ago: timedelta, **extra):
    """A scheduled strategy started `started_ago`, whose stop time was `stopped_ago`."""
    now = datetime.now(IST)
    return {
        "exchange": "NSE",
        "is_scheduled": True,
        "schedule_start": (now - started_ago).strftime("%H:%M"),
        "schedule_stop": (now - stopped_ago).strftime("%H:%M"),
        "schedule_days": WEEK,
        "last_started": (now - started_ago).isoformat(),
        "is_running": True,
        "pid": 2_147_000_000,
        **extra,
    }


def test_restart_does_not_revive_a_strategy_past_its_stop(ps):
    module, calls = ps
    module.STRATEGY_CONFIGS["s"] = _strategy(timedelta(hours=3), timedelta(hours=1))
    module.restore_strategy_states()
    assert calls["started"] == []
    assert module.STRATEGY_CONFIGS["s"]["is_running"] is False


def test_restart_stops_a_surviving_process_past_its_stop(ps, monkeypatch):
    module, calls = ps
    module.STRATEGY_CONFIGS["s"] = _strategy(timedelta(hours=3), timedelta(hours=1))
    monkeypatch.setattr(module, "restore_running_strategy_process", lambda sid, cfg: True)
    module.restore_strategy_states()
    assert calls == {"started": [], "stopped": ["s"]}


def test_restart_still_revives_a_strategy_before_its_stop(ps):
    module, calls = ps
    module.STRATEGY_CONFIGS["s"] = _strategy(timedelta(hours=1), -timedelta(hours=1))
    module.restore_strategy_states()
    assert calls["started"] == ["s"]


def test_enforcer_makes_a_stop_that_was_missed(ps, monkeypatch):
    module, calls = ps
    module.STRATEGY_CONFIGS["s"] = _strategy(timedelta(hours=3), timedelta(minutes=10))
    monkeypatch.setattr(module, "_is_strategy_running", lambda sid, cfg: True)
    module.market_hours_enforcer()
    assert calls["stopped"] == ["s"]


def _waiting(**extra):
    return {
        "is_running": False,
        "is_error": True,
        "error_message": "Waiting for master contracts to be downloaded",
        **extra,
    }


def test_login_does_not_start_a_waiting_strategy_the_trader_stopped(ps):
    module, calls = ps
    module.STRATEGY_CONFIGS["s"] = _waiting(manually_stopped=True)
    module.check_and_start_pending_strategies()
    assert calls["started"] == []


def test_login_after_the_stop_time_does_not_start_a_waiting_strategy(ps):
    module, calls = ps
    now = datetime.now(IST)
    module.STRATEGY_CONFIGS["s"] = _waiting(
        is_scheduled=True,
        schedule_stop=(now - timedelta(hours=1)).strftime("%H:%M"),
        schedule_days=WEEK,
        error_time=(now - timedelta(hours=3)).isoformat(),
    )
    module.check_and_start_pending_strategies()
    assert calls["started"] == []
    assert not module.STRATEGY_CONFIGS["s"].get("is_error")


# -- OpenScript -----------------------------------------------------------------


@pytest.fixture
def openscript(tmp_path, monkeypatch):
    import blueprints.openscript_runner as runner
    import services.openscript_running as running

    monkeypatch.setattr(running, "STATE_FILE", tmp_path / "openscript_running.json")
    monkeypatch.setattr(runner, "SCHEDULES_FILE", tmp_path / "schedules.json")
    now = datetime.now(IST)
    runner._save_schedules(
        {
            "range.oscript": {
                "start_time": (now - timedelta(hours=3)).strftime("%H:%M"),
                "stop_time": (now - timedelta(hours=1)).strftime("%H:%M"),
                "days": WEEK,
            }
        }
    )
    run_id = runner._as_run_id("range.oscript")
    since = (now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S IST")
    running._save({run_id: {"pid": 2_147_000_000, "since": since}})
    return runner, running, run_id


def test_restart_does_not_revive_a_script_past_its_stop(openscript, monkeypatch):
    import services.openscript_runner_service as service

    runner, running, run_id = openscript
    started = []
    monkeypatch.setattr(service, "start_run", lambda rid: started.append(rid) or (True, "ok"))
    service.restore_runs(skip=runner._missed_scheduled_stop)
    assert started == []
    assert run_id not in running.all_running()


def test_sweep_makes_a_script_stop_that_was_missed(openscript, monkeypatch):
    runner, _running, _run_id = openscript
    stopped = []
    monkeypatch.setattr(runner, "stop_run", lambda name: stopped.append(name) or (True, "paused"))
    monkeypatch.setattr(runner, "reap_finished_runs", lambda: [])
    runner._reap_quietly()
    assert stopped == ["range.oscript"]
