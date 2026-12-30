"""The strategy day loss limit across a Sandbox/Live switch: a paper profit never lifts a Live loss, nor a
Live profit a paper one, and a loss on either side still counts (only stricter than summing both)."""

import pytest

from database import strategy_module_db as store
from services.strategy_module import engine


@pytest.fixture(autouse=True)
def fresh_tables():
    store.init_db()
    yield
    store.db_session.remove()


def _run(strategy_id: int, mode: str, pnl: float | None = None) -> int:
    run_id = int(store.create_run(strategy_id=strategy_id, mode=mode, broker=mode).id)
    if pnl is not None:
        assert store.finish_run(run_id, "manual", pnl_realized=pnl)
    return run_id


def _banked(strategy_id: int, open_run: int) -> float:
    return engine._session_banked_pnl({"id": strategy_id, "daily_loss_limit_inr": 100}, open_run)


@pytest.mark.parametrize(("mine", "other"), [("live", "sandbox"), ("sandbox", "live")])
def test_the_other_venues_profit_does_not_offset_this_venues_loss(mine, other):
    sid = 920001 if mine == "live" else 920002
    _run(sid, other, 500)
    _run(sid, mine, -80)
    assert _banked(sid, _run(sid, mine)) == -80


@pytest.mark.parametrize(("mine", "other"), [("live", "sandbox"), ("sandbox", "live")])
def test_the_other_venues_loss_still_counts(mine, other):
    sid = 920003 if mine == "live" else 920004
    _run(sid, other, -60)
    _run(sid, mine, 20)
    assert _banked(sid, _run(sid, mine)) == -40
