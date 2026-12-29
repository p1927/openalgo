"""A stop order waiting for approval pings again each day (Trade D735)."""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import pytz

# restx_api first: see the note in test_strategy_module_order_dispatch.py.
import restx_api  # noqa: F401
from database import action_center_db as db
from services import order_router_service as router
from utils.event_bus import bus

USER = "reping_test_user"
IST = pytz.timezone("Asia/Kolkata")


@pytest.fixture(autouse=True)
def clean():
    db.init_db()

    def purge():
        db.PendingOrder.query.filter_by(user_id=USER).delete()
        db.db_session.commit()
        router._reping_day.clear()

    purge()
    yield
    purge()


def _queue(**order):
    order = {"symbol": "NIFTY28MAY2624000CE", "action": "SELL", "quantity": 65, **order}
    return db.create_pending_order(USER, "placeorder", order)


def _pings(order_id, at):
    """What the job published for this order when run at ``at``."""
    with patch.object(bus, "publish") as publish:
        router.reping_waiting_stops(at)
    return [c.args[0] for c in publish.call_args_list if f"#{order_id} " in c.args[0].subject]


def _morning(days, hour=10):
    day = datetime.now(IST).date() + timedelta(days=days)
    return IST.localize(datetime(day.year, day.month, day.day, hour))


@pytest.mark.parametrize("order", [{"pricetype": "SL-M"}, {"pricetype": "SL"}, {"stop_loss_exit": True}])
def test_a_waiting_stop_pings_once_on_each_later_day(order):
    order_id = _queue(**order)
    assert _pings(order_id, _morning(0, 23)) == []  # the day it was queued: it pinged then
    assert _pings(order_id, _morning(1, 8)) == []  # not in the night
    [ping] = _pings(order_id, _morning(1))
    assert ping.username == USER and "still waits" in ping.subject
    assert _pings(order_id, _morning(1, 15)) == []
    assert len(_pings(order_id, _morning(2))) == 1
    assert db.get_user_pending_order(order_id, USER).status == "pending"


def test_an_order_that_is_not_a_stop_or_is_handled_does_not_ping():
    entry = _queue(pricetype="MARKET")
    stop = _queue(pricetype="SL-M")
    db.reject_pending_order(stop, "no", USER, USER)
    assert _pings(entry, _morning(1)) == []
    assert _pings(stop, _morning(1)) == []
