"""Trade D712/D714 for signal alerts, and D712 counted over the whole account (D703).

A signal exit never sells a long that covers a held short, a signal short entry waits for its hedge
to be shown filled, and neither ever holds a buy-back or a whole-run stop.
"""

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

import restx_api  # noqa: F401  (imported first: see test_strategy_module_order_dispatch.py)
from database import strategy_module_db as store
from services.strategy_module import (
    engine,
    order_dispatch,
    order_events,
    recovery,
    signals,
    state,
    symbol_resolver,
)

USER = "hedge_signal_user"
LONG, SHORT = "NIFTY30DEC3024500CE", "NIFTY30DEC3024000CE"


class Broker:
    """Accepts orders, fills them only when told to, and keeps the position book."""

    def __init__(self):
        self.sent = []  # (action, symbol)
        self.orders = {}
        self.answer = "accept"  # or "reject", "lose"
        self.fill_at_once = False
        self.readable = True
        self.others = []  # positions of other runs and agents
        self.reads = 0
        self.hand_trades = []  # fills no strategy placed
        self.trades_readable = True
        self.unlisted = set()  # orders the trade book does not show yet
        self.clock = 0

    def at(self):
        self.clock += 1
        return f"10:{self.clock // 60:02d}:{self.clock % 60:02d}"

    def trade(self, symbol, action, quantity=65, product="NRML"):
        self.hand_trades.append(
            {"orderid": f"M{self.clock}", "symbol": symbol, "exchange": "NFO", "action": action,
             "product": product, "quantity": quantity, "timestamp": self.at()}
        )  # fmt: skip

    def tradebook(self, mode, api_key, binding=None):
        if not self.trades_readable:
            return False, {"message": "down"}
        mine = [
            {**o, "quantity": o["filled_quantity"]}
            for i, o in self.orders.items()
            if o["filled_quantity"] and i not in self.unlisted
        ]
        return True, {"data": mine + self.hand_trades}

    def dispatch(self, **kwargs):
        order = kwargs["order"]
        self.sent.append((order["action"], order["symbol"]))
        if self.answer != "accept":
            return order_dispatch.DispatchResult(
                ok=False, error=self.answer, unknown=self.answer == "lose"
            )
        order_id = f"H{len(self.orders) + 1}"
        self.orders[order_id] = {
            "orderid": order_id,
            "symbol": order["symbol"],
            "action": order["action"],
            "order_status": "open",
            "quantity": int(order["quantity"]),
            "filled_quantity": 0,
            "exchange": order["exchange"],
            "product": order["product"],
        }
        if self.fill_at_once:
            self.fill(order_id)
        return order_dispatch.DispatchResult(ok=True, broker_order_id=order_id)

    def fill(self, order_id, quantity=None, status="complete"):
        order = self.orders[order_id]
        order.update(
            order_status=status,
            filled_quantity=order["quantity"] if quantity is None else quantity,
            average_price=50.0,
            timestamp=self.at(),
        )

    def push(self):
        """Every fact the broker holds, over the order stream."""
        for order_id, order in list(self.orders.items()):
            order_events.apply_order_snapshot(order_id, dict(order))

    def status(self, **kwargs):
        order = self.orders.get(kwargs["broker_order_id"])
        return order_dispatch.OrderStatusResult(ok=order is not None, order=order and dict(order))

    def positions(self, mode, api_key, binding=None):
        self.reads += 1
        if not self.readable:
            return False, {"message": "down"}
        net = {}
        for order in self.orders.values():
            sign = 1 if order["action"] == "BUY" else -1
            key = (order["symbol"], order["exchange"], order["product"])
            net[key] = net.get(key, 0) + sign * order["filled_quantity"]
        rows = [{"symbol": s, "exchange": e, "product": p, "quantity": q} for (s, e, p), q in net.items()]
        return True, {"data": rows + self.others}


def _other(symbol, quantity):
    return {"symbol": symbol, "exchange": "NFO", "product": "NRML", "quantity": quantity}


@pytest.fixture
def broker(monkeypatch, module_sleep):
    store.db_session.remove()
    store.init_db()

    def purge():
        for row in store.list_strategies(USER):
            for run in store.list_runs(row["id"]):
                state.clear_run_state(run["id"])
                if run["stopped_at"] is None:
                    store.finish_run(run["id"], "error")
            store.set_strategy_status(row["id"], "stopped", None)
            store.delete_strategy(row["id"], USER)
        store.clear_strategy_module_cache()
        engine._held_hedges.clear()
        engine._account_holds.clear()
        engine._sent_exits.clear()
        signals._held_shorts.clear()

    purge()
    fake = Broker()
    monkeypatch.setattr(order_dispatch, "dispatch_order", fake.dispatch)
    monkeypatch.setattr(order_dispatch, "fetch_order_status", fake.status)
    monkeypatch.setattr(order_dispatch, "fetch_positions", fake.positions)
    monkeypatch.setattr(order_dispatch, "fetch_tradebook", fake.tradebook)
    monkeypatch.setattr(order_dispatch, "cancel_order", lambda **kw: order_dispatch.DispatchResult(ok=False))
    monkeypatch.setattr(symbol_resolver, "contract_exists", lambda *a: True)
    monkeypatch.setattr(symbol_resolver, "resolve_quantity", lambda qty, *a: (int(qty), 1, None))
    module_sleep(engine, lambda s: None)
    with (
        patch.object(engine, "_api_key_for", return_value="k"),
        patch.object(signals, "_api_key_for", return_value="k"),
        patch.object(engine, "_subscribe_run"),
        patch.object(engine, "_unsubscribe_run"),
    ):
        yield fake
    purge()


def _make(name="Signal spread", product="NRML", legs=None):
    legs = legs or [
        {"id": i, "symbol": symbol, "exchange": "NFO", "side": side, "qty": 65, "segment": "options",
         "trail": {"x": 0, "y": 0}}
        for i, symbol, side in ((1, LONG, "both"), (2, SHORT, "short"))
    ]
    created, error = store.create_strategy(
        USER,
        {
            "name": name,
            "underlying": "MULTI",
            "underlying_exchange": "NSE",
            "universe_tab": "stocks_fno",
            "strategy_kind": "signal",
            "direction": "both",
            "strategy_type": "positional",
            "product": product,
            "legs": legs,
        },
    )
    assert error is None, error
    return created["id"]


def _signal(sid, action, leg_id):
    return signals.handle_signal(store.get_strategy(sid, USER), action, leg_id=leg_id)


def _run_id(sid):
    return store.get_strategy(sid, USER).current_run_id


def _events(sid, kind):
    return [
        e for e in store.list_events(sid) if e["kind"] == kind and e["severity"] == "critical"
    ]


def _spread(broker):
    """A filled long (leg 1) and short (leg 2), placed by alerts."""
    broker.fill_at_once = True
    sid = _make()
    assert _signal(sid, "long_entry", 1).ok
    broker.push()
    assert _signal(sid, "short_entry", 2).ok
    broker.push()
    broker.sent.clear()
    return sid


def test_a_signal_short_waits_for_the_hedge_to_fill(broker):
    sid = _make()
    assert _signal(sid, "long_entry", 1).ok
    for _ in range(3):
        result = _signal(sid, "short_entry", 2)
        assert not result.ok and "not shown filled" in result.error
    assert broker.sent == [("BUY", LONG)]
    assert len(_events(sid, "leg_entry_rejected")) == 1

    broker.fill("H1")  # no push: the wait reads the order itself
    assert _signal(sid, "short_entry", 2).ok
    assert broker.sent[-1] == ("SELL", SHORT)


@pytest.mark.parametrize("hedge", ["part_cancelled", "rejected", "lost"])
def test_a_part_filled_refused_or_unanswered_hedge_holds_the_short(broker, hedge):
    sid = _make()
    if hedge != "part_cancelled":
        broker.answer = "reject" if hedge == "rejected" else "lose"
    _signal(sid, "long_entry", 1)
    if hedge == "part_cancelled":
        broker.fill("H1", quantity=30, status="cancelled")
    broker.answer = "accept"

    assert not _signal(sid, "short_entry", 2).ok
    assert [a for a, _ in broker.sent] == ["BUY"]


def test_a_long_still_being_placed_holds_the_short(broker):
    sid = _make()
    assert _signal(sid, "short_entry", 2).ok  # no long in the run: an outright short goes out
    broker.fill("H1")
    broker.push()
    assert _signal(sid, "short_exit", 2).ok
    broker.fill("H2")
    broker.push()
    state.claim_signal_entry(_run_id(sid), 1, "B")

    assert not _signal(sid, "short_entry", 2).ok


def test_a_signal_exit_keeps_the_long_until_the_short_is_bought_back(broker):
    sid = _spread(broker)
    for _ in range(2):
        result = _signal(sid, "long_exit", 1)
        assert not result.ok and "send the alert again" in result.error
    assert broker.sent == []
    assert len(_events(sid, "leg_exit_rejected")) == 1

    broker.readable = False  # a buy-back never reads the book, so nothing holds it
    broker.fill_at_once = True
    assert _signal(sid, "short_exit", 2).ok
    assert broker.sent == [("BUY", SHORT)]
    broker.push()
    broker.readable = True
    assert _signal(sid, "long_exit", 1).ok
    assert broker.sent[-1] == ("SELL", LONG)


def test_a_flip_that_would_sell_the_hedge_sends_nothing(broker):
    sid = _spread(broker)

    assert not _signal(sid, "short_entry", 1).ok
    assert broker.sent == []
    assert len(_events(sid, "leg_exit_rejected")) == 1


def test_the_hold_survives_a_restart(broker):
    sid = _spread(broker)
    run_id = _run_id(sid)
    assert store.write_checkpoint(run_id, state.snapshot_for_checkpoint(state.get_run_state(run_id)))
    state.clear_run_state(run_id)
    assert recovery.recover_run(run_id).ok

    assert not _signal(sid, "long_exit", 1).ok
    assert broker.sent == []


def test_a_resting_hedge_still_holds_the_short_after_a_restart(broker):
    sid = _make()
    assert _signal(sid, "long_entry", 1).ok
    run_id = _run_id(sid)
    assert store.write_checkpoint(run_id, state.snapshot_for_checkpoint(state.get_run_state(run_id)))
    state.clear_run_state(run_id)
    assert recovery.recover_run(run_id).ok

    assert not _signal(sid, "short_entry", 2).ok
    assert broker.sent == [("BUY", LONG)]


def _long_only(broker):
    broker.fill_at_once = True
    sid = _make()
    assert _signal(sid, "long_entry", 1).ok
    broker.push()
    broker.sent.clear()
    return sid


@pytest.mark.parametrize("readable", [True, False])
def test_a_leg_stop_counts_the_whole_account(broker, readable):
    sid = _long_only(broker)
    run_id = _run_id(sid)
    strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
    broker.others = [_other(SHORT, -65)]  # another run's, or an agent's, short
    broker.readable = readable
    for _ in range(3):  # the stop fires again on every tick
        [out] = engine._exit_legs(run_id, strategy, [1], "exit_sl", "sandbox", "k", USER)
    assert out["held_back"] and broker.sent == [] and broker.reads == 1
    assert len(_events(sid, "leg_exit_rejected")) == 1
    assert state.get_run_state(run_id)["legs"]["1"].get("exit_claim_token") is None

    broker.others, broker.readable = [], True
    assert engine.close_leg(run_id, 1, USER)["ok"]  # a click reads again at once
    assert broker.sent == [("SELL", LONG)]


@pytest.mark.parametrize(
    "others",
    [
        [_other("NIFTY30DEC3024000PE", -65)],
        [_other("BANKNIFTY30DEC3052000CE", -30)],
        [_other("NIFTY27JAN3124600CE", 65), _other(SHORT, -65)],  # still covered without this long
    ],
)
def test_an_account_short_this_long_does_not_cover_holds_nothing(broker, others):
    sid = _long_only(broker)
    broker.others = others

    assert _signal(sid, "long_exit", 1).ok
    assert broker.sent == [("SELL", LONG)]


@pytest.mark.parametrize("reason", ["manual", "scheduler", "kill_switch"])
def test_a_whole_run_stop_is_not_held_by_the_account_and_buys_back_first(broker, reason):
    sid = _spread(broker)
    run_id = _run_id(sid)
    broker.others = [_other(SHORT, -650)]
    broker.readable = False

    engine.stop_run(run_id, USER, reason=reason)

    assert broker.sent == [("BUY", SHORT), ("SELL", LONG)]


@pytest.mark.parametrize("side", ["long", "short"])
def test_an_exit_after_a_hand_close_sends_nothing(broker, side):
    """Trade D771: the Positions page closed it, so the exit would open the opposite position."""
    broker.fill_at_once = True
    sid = _make()
    leg_id, symbol = (1, LONG) if side == "long" else (2, SHORT)
    assert _signal(sid, f"{side}_entry", leg_id).ok
    broker.push()
    broker.sent.clear()
    run_id = _run_id(sid)
    strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
    broker.others = [_other(symbol, -65 if side == "long" else 65)]  # the hand close
    broker.trade(symbol, "SELL" if side == "long" else "BUY")

    [out] = engine._exit_legs(run_id, strategy, [leg_id], "exit_sl", "sandbox", "k", USER)

    assert out["held_back"]
    assert broker.sent == []
    assert state.get_run_state(run_id)["legs"][str(leg_id)]["status"] == "open"

    engine.stop_run(run_id, USER)  # a stop someone asked for ends the leg with no order

    assert broker.sent == []
    assert store.get_run(run_id).stopped_at is not None


@pytest.mark.parametrize(
    "case", ["closed_before_the_entry", "trade_book_lags", "trade_book_unreadable"]
)
def test_a_stop_on_a_lagging_book_keeps_the_held_leg(broker, case):
    """Closed and re-entered the same day, the book lists zero until it shows the new fill."""
    broker.fill_at_once = True
    broker.trade(LONG, "BUY")
    broker.trade(LONG, "SELL")
    sid = _long_only(broker)
    run_id = _run_id(sid)
    if case == "trade_book_lags":
        broker.unlisted = set(broker.orders)
    broker.trades_readable = case != "trade_book_unreadable"
    broker.others = [_other(LONG, -65)]  # the book still shows the earlier round trip only

    engine.stop_run(run_id, USER)

    assert broker.sent == []
    assert store.get_run(run_id).stopped_at is None
    assert state.get_run_state(run_id)["legs"]["1"]["status"] == "open"

    broker.others = []  # the book catches up
    engine.stop_run(run_id, USER)

    assert broker.sent == [("SELL", LONG)]


@pytest.mark.parametrize("kind", ["exit_sl", "exit_close_all"])
def test_a_squared_off_mis_leg_is_not_ended_on_one_lagging_book_read(broker, monkeypatch, kind):
    """Past square-off, a leg entered today can be held while the book still lists it at zero."""
    broker.fill_at_once = True
    broker.trade(LONG, "BUY", product="MIS")
    broker.trade(LONG, "SELL", product="MIS")
    sid = _make(product="MIS")
    assert _signal(sid, "long_entry", 1).ok
    broker.push()
    broker.sent.clear()
    run_id = _run_id(sid)
    strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
    monkeypatch.setattr(engine, "_squared_off_mis", lambda *_a: True)
    lagging = {**_other(LONG, -65), "product": "MIS"}  # the earlier round trip only
    broker.others = [lagging]

    [out] = engine._exit_legs(run_id, strategy, [1], kind, "sandbox", "k", USER)

    assert out["held_back"] and broker.sent == []
    assert state.get_run_state(run_id)["legs"]["1"]["status"] == "open"

    broker.trade(LONG, "SELL", product="MIS")  # the broker's own square-off reaches the trade book
    engine._exit_legs(run_id, strategy, [1], kind, "sandbox", "k", USER)

    assert broker.sent == []
    assert state.get_run_state(run_id)["legs"]["1"]["status"] != "open"


def test_a_carried_leg_closed_by_hand_is_ended_without_its_entry_trade(broker):
    sid = _long_only(broker)
    run_id = _run_id(sid)
    entry_id = state.get_run_state(run_id)["legs"]["1"]["entry_order_id"]
    store.db_session.query(store.SmStrategyOrder).filter_by(id=entry_id).update(
        {"placed_at": store.utcnow() - timedelta(days=3)}
    )
    store.db_session.commit()
    broker.unlisted = set(broker.orders)  # an earlier day's fill is not in today's trade book
    broker.others = [_other(LONG, -65)]

    engine.stop_run(run_id, USER)

    assert broker.sent == []
    assert store.get_run(run_id).stopped_at is not None


def test_two_runs_shorts_with_one_bought_back_by_hand_exit_only_one(broker):
    broker.fill_at_once = True
    runs = []
    for name in ("first", "second"):
        sid = _make(name)
        assert _signal(sid, "short_entry", 2).ok
        broker.push()
        runs.append((sid, _run_id(sid)))
    broker.sent.clear()
    broker.others = [_other(SHORT, 65)]  # one of the two, bought back by hand

    for sid, run_id in runs:
        strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
        engine._exit_legs(run_id, strategy, [2], "exit_sl", "sandbox", "k", USER)
        broker.push()

    assert broker.sent == [("BUY", SHORT)]


@pytest.mark.parametrize("filled", [False, True])
@pytest.mark.parametrize("hand_closed", [False, True])
def test_a_lagging_book_does_not_let_two_exits_close_the_same_quantity(
    broker, monkeypatch, hand_closed, filled
):
    """Trade D771: two runs short one contract. With one bought back by hand the book has room for one
    exit only, however long it takes to show the first; with none, both still go."""
    broker.fill_at_once = True
    runs = []
    for name in ("first", "second"):
        sid = _make(name)
        assert _signal(sid, "short_entry", 2).ok
        broker.push()
        runs.append((sid, _run_id(sid)))
    broker.sent.clear()
    if hand_closed:
        broker.others = [_other(SHORT, 65)]
    broker.fill_at_once = False
    _, stale = broker.positions("sandbox", "k")
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, stale))  # never catches up

    for sid, run_id in runs:
        strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
        engine._exit_legs(run_id, strategy, [2], "exit_sl", "sandbox", "k", USER)
        if filled:
            broker.fill(list(broker.orders)[-1])
            broker.push()

    assert broker.sent == [("BUY", SHORT)] * (1 if hand_closed else 2)


def test_an_expired_filled_exit_still_counts_through_a_later_one(broker, monkeypatch):
    """Trade D771: the later exit read a book that did not show the earlier one, so it keeps counting it."""
    broker.fill_at_once = True
    runs = []
    for name in ("first", "second", "third"):
        sid = _make(name)
        assert _signal(sid, "short_entry", 2).ok
        broker.push()
        runs.append((store.strategy_to_dict(store.get_strategy(sid, USER)), _run_id(sid)))
    broker.sent.clear()
    broker.others = [_other(SHORT, 65)]  # one of the three was bought back by hand
    _, stale = broker.positions("sandbox", "k")
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, stale))

    later = [timedelta()]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + later[0]

    monkeypatch.setattr(engine, "datetime", Clock)

    for which, seconds in enumerate((0, 40, 70)):  # the first is forgotten before the third
        later[0] = timedelta(seconds=seconds)
        strategy, run_id = runs[which]
        engine._exit_legs(run_id, strategy, [2], "exit_sl", "sandbox", "k", USER)
        broker.push()

    assert broker.sent == [("BUY", SHORT)] * 2


def _short_runs(broker, *names):
    """Runs each short 65 of one contract, as (strategy, run_id), with orders then left working."""
    broker.fill_at_once = True
    runs = []
    for name in names:
        sid = _make(name)
        assert _signal(sid, "short_entry", 2).ok
        broker.push()
        runs.append((store.strategy_to_dict(store.get_strategy(sid, USER)), _run_id(sid)))
    broker.sent.clear()
    broker.fill_at_once = False
    return runs


def _stop_fires(run):
    strategy, run_id = run
    [out] = engine._exit_legs(run_id, strategy, [2], "exit_sl", "sandbox", "k", USER)
    return out


@pytest.mark.parametrize("when", ["on_dispatch", "on_an_alert", "by_the_broker_later"])
def test_a_refused_exit_does_not_hold_another_of_the_same_contract(broker, when):
    """Trade D771: an exit the broker refused closed nothing, so it counts against no other."""
    first, second = _short_runs(broker, "first", "second")
    broker.others = [_other(SHORT, 65)]  # one of the two was bought back by hand

    if when == "by_the_broker_later":
        assert _stop_fires(first)["ok"]
        broker.fill(list(broker.orders)[-1], quantity=0, status="rejected")
        broker.push()
    else:
        broker.answer = "reject"
        if when == "on_an_alert":
            assert not _signal(first[0]["id"], "short_exit", 2).ok
        else:
            assert not _stop_fires(first)["ok"]
        broker.answer = "accept"

    out = _stop_fires(second)

    assert out["ok"], out


def test_a_refused_exit_is_retried_after_another_went_out(broker):
    first, second = _short_runs(broker, "first", "second")
    assert _stop_fires(first)["ok"]
    refused = list(broker.orders)[-1]
    assert _stop_fires(second)["ok"]
    broker.fill(list(broker.orders)[-1])
    broker.fill(refused, quantity=0, status="rejected")
    broker.push()

    out = _stop_fires(first)

    assert out["ok"], out


def test_an_expired_exit_still_counts_through_one_sent_after_it(broker, monkeypatch):
    """Trade D771: the later exit read a book that did not show the earlier one, so it keeps counting it."""
    runs = _short_runs(broker, "first", "second", "third")
    broker.others = [_other(SHORT, 65)]  # one of the three was bought back by hand
    _, stale = broker.positions("sandbox", "k")
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, stale))
    later = [timedelta()]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + later[0]

    monkeypatch.setattr(engine, "datetime", Clock)

    for run, seconds in zip(runs, (0, 40, 70), strict=True):  # the first expires before the third
        later[0] = timedelta(seconds=seconds)
        broker.fill_at_once = True
        _stop_fires(run)
        broker.push()

    assert broker.sent == [("BUY", SHORT)] * 2


def test_an_exit_already_sent_does_not_hold_a_position_entered_after_it(broker):
    broker.fill_at_once = True
    sid = _make()
    for _ in range(2):
        assert _signal(sid, "short_entry", 2).ok
        broker.push()
        strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
        [out] = engine._exit_legs(_run_id(sid), strategy, [2], "exit_sl", "sandbox", "k", USER)
        assert out["ok"], out
        broker.push()


def test_an_exit_sent_on_an_unreadable_book_still_counts(broker, monkeypatch):
    """Trade D771: the next exit reads a book that does not show it yet."""
    first, second, third = _short_runs(broker, "first", "second", "third")
    broker.others = [_other(SHORT, 130)]  # two of the three were bought back by hand
    _, stale = broker.positions("sandbox", "k")

    broker.readable = False
    assert _stop_fires(first)["ok"]
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, stale))

    assert _stop_fires(second)["held_back"]
    assert _stop_fires(third)["held_back"]
    assert broker.sent == [("BUY", SHORT)]


def test_a_leg_entered_again_keeps_its_earlier_exit_counted(broker, monkeypatch):
    """Trade D771: its second exit must not replace the count of its first."""
    first, second = _short_runs(broker, "first", "second")
    broker.others = [_other(SHORT, 65)]  # one of the two was bought back by hand
    broker.fill_at_once = True
    assert _stop_fires(first)["ok"]
    broker.push()
    assert _signal(first[0]["id"], "short_entry", 2).ok
    broker.push()
    _, book = broker.positions("sandbox", "k")
    # The book shows the new entry but not yet the first buy-back.
    stale = {"data": [*book["data"], _other(SHORT, -65)]}
    monkeypatch.setattr(order_dispatch, "fetch_positions", lambda *a: (True, stale))
    assert _stop_fires(first)["ok"]
    broker.push()
    broker.sent.clear()

    assert _stop_fires(second)["held_back"]
    assert broker.sent == []


def _later(monkeypatch, seconds):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=seconds)

    monkeypatch.setattr(engine, "datetime", Clock)


def test_a_retried_part_filled_exit_is_counted_once(broker, monkeypatch):
    """Trade D771: the retry replaces the exit it repeats, so another run's stop still fires."""
    first, second = _short_runs(broker, "first", "second")
    assert _stop_fires(first)["ok"]
    broker.fill(list(broker.orders)[-1], quantity=25, status="cancelled")
    broker.push()
    assert _stop_fires(first)["ok"]  # the other 40, left working
    _later(monkeypatch, 70)

    out = _stop_fires(second)

    assert out["ok"], out


def test_a_settled_unread_exit_expires_while_the_leg_entered_again_is_exiting(broker, monkeypatch):
    """Trade D771: the new position's working exit does not keep the old position's one counted."""
    first, second = _short_runs(broker, "first", "second")
    broker.fill_at_once = True
    broker.readable = False
    assert _stop_fires(first)["ok"]
    broker.push()
    broker.readable = True
    assert _signal(first[0]["id"], "short_entry", 2).ok
    broker.push()
    broker.fill_at_once = False
    assert _stop_fires(first)["ok"]  # left working
    _later(monkeypatch, 70)

    out = _stop_fires(second)

    assert out["ok"], out


@pytest.mark.parametrize("product", ["NRML", "CNC"])
@pytest.mark.parametrize("settled", [False, True])
def test_a_cash_leg_stop_is_not_held_as_closed_outside(broker, product, settled):
    """An NRML strategy trades cash as CNC, and T+1 moves CNC shares out of the position book."""
    broker.fill_at_once = True
    leg = {"id": 1, "symbol": "SBIN", "exchange": "NSE", "side": "long", "qty": 10,
           "segment": "cash", "trail": {"x": 0, "y": 0}}  # fmt: skip
    sid = _make(product=product, legs=[leg])
    assert _signal(sid, "long_entry", 1).ok
    broker.push()
    broker.sent.clear()
    if settled:  # in holdings now; the book may still list the contract at nothing
        broker.others = [{"symbol": "SBIN", "exchange": "NSE", "product": "CNC", "quantity": -10}]
    run_id = _run_id(sid)
    strategy = store.strategy_to_dict(store.get_strategy(sid, USER))

    [out] = engine._exit_legs(run_id, strategy, [1], "exit_close_all", "sandbox", "k", USER)

    assert out["ok"], out
    assert broker.sent == [("SELL", "SBIN")]


def test_a_derivative_leg_of_a_cnc_strategy_is_looked_up_as_nrml(broker):
    broker.fill_at_once = True
    leg = {"id": 1, "symbol": LONG, "exchange": "NFO", "side": "long", "qty": 65,
           "segment": "options", "trail": {"x": 0, "y": 0}}  # fmt: skip
    sid = _make(product="CNC", legs=[leg])
    assert _signal(sid, "long_entry", 1).ok
    broker.push()
    broker.sent.clear()

    assert _signal(sid, "long_exit", 1).ok
    assert broker.sent == [("SELL", LONG)]


def test_a_held_long_does_not_say_there_is_no_short_to_buy_back(broker):
    """Another holder's short nets this long flat in the book: the hold must say so."""
    sid = _long_only(broker)
    strategy = store.strategy_to_dict(store.get_strategy(sid, USER))
    broker.others = [_other(LONG, -65)]

    [out] = engine._exit_legs(_run_id(sid), strategy, [1], "exit_sl", "sandbox", "k", USER)

    assert out["held_back"] and "offsets it, or it was closed outside" in out["error"]


def _proof(broker, monkeypatch, entry, sale, sale_order="M1", **entry_extra):
    """D771's proof for a long bought today, against a trade book with these two times."""
    broker.fill_at_once = True
    sid = _long_only(broker)
    run_id = _run_id(sid)
    row = {"symbol": LONG, "exchange": "NFO", "product": "NRML", "quantity": 65}
    rows = [
        {**row, "orderid": "H1", "action": "BUY", "timestamp": entry, **entry_extra},
        {**row, "orderid": sale_order, "action": "SELL", "timestamp": sale},
    ]
    monkeypatch.setattr(order_dispatch, "fetch_tradebook", lambda *a: (True, {"data": rows}))
    leg = state.get_run_state(run_id)["legs"]["1"]
    return engine._closed_outside_in_trades(run_id, leg, "sandbox", "k", None)


@pytest.mark.parametrize(
    "entry, sale, proven",
    [
        ("10:05:00", "10:20:00", True),
        ("9:20:00", "10:05:00", True),
        ("30-Dec-2026 10:05:00", "30-Dec-2026 10:20:00", True),
        ("2026-12-30T10:05:00Z", "2026-12-30T10:20:00.5Z", True),
        ("10:05:00", "9:20:00", False),  # an unpadded hour sorts after "10" as text
        ("2026-12-30 10:05:00", "30-12-2026 09:00:00", False),  # two formats in one book
        ("2026-12-30 10:05:00", "Invalid date format", False),  # fivepaisa's fallback
        ("10:05:00", "02:20:00 PM", False),
        ("2026-12-30", "2026-12-30", False),  # a date and no time
    ],
)
def test_a_hand_close_is_proven_only_by_times_that_can_be_ordered(
    broker, monkeypatch, entry, sale, proven
):
    assert _proof(broker, monkeypatch, entry, sale) is proven


def test_an_order_time_does_not_prove_a_hand_close(broker, monkeypatch):
    """The entry order was made at 10:00; a sale at 10:01 may still be before its fill."""
    assert _proof(broker, monkeypatch, "10:00:00", "10:01:00", order_time=True) is False


def test_a_failed_order_lookup_does_not_make_a_strategy_order_a_hand_order(broker, monkeypatch):
    real = store.db_session.query

    def query(*entities):
        found = real(*entities)
        filter_by = found.filter_by

        def failing(**criteria):
            if "broker_order_id" in criteria:
                raise RuntimeError("database is locked")
            return filter_by(**criteria)

        found.filter_by = failing
        return found

    monkeypatch.setattr(store.db_session, "query", query)
    assert _proof(broker, monkeypatch, "10:05:00", "10:20:00") is False
