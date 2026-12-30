"""A level a replayed bar crossed fills the resting order, though no quote showed it."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from database.sandbox_db import (
    SandboxFunds,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxOrders,
    SandboxPositions,
    SandboxReplayMark,
    SandboxTrades,
    db_session,
)
from sandbox import replay_range
from sandbox.catch_up_processor import catch_up_gtts
from sandbox.execution_engine import ExecutionEngine
from sandbox.fund_manager import FundManager
from sandbox.gtt_manager import GTTManager, expire_due_gtts
from sandbox.order_manager import OrderManager
from sandbox.squareoff_manager import SquareOffManager
from sandbox.websocket_execution_engine import WebSocketExecutionEngine

USER = "replay-range-user"
REAL_BARS = replay_range._bars
PLACED = 1000.0


def _wipe():
    replay_range._since.clear()
    replay_range._swept_minute = None
    SandboxReplayMark.query.delete()
    ids = [g.gtt_id for g in SandboxGTT.query.filter_by(user_id=USER)]
    SandboxGTTLeg.query.filter(SandboxGTTLeg.gtt_id.in_(ids)).delete()
    for model in (SandboxGTT, SandboxOrders, SandboxTrades, SandboxFunds, SandboxPositions):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


@pytest.fixture
def market(monkeypatch):
    """The LTP stays at 100; ``market.bars`` is what traded, ``market.now`` the replay clock."""

    class Market:
        now = PLACED
        bars: list = []
        ltp = 100
        stale = False

        def quote(self, *args, **kwargs):
            return {
                "ltp": self.ltp,
                "bid": 0,
                "ask": 0,
                "high": 120,
                "low": 80,
                "stale": self.stale,
            }

        def bar(self, ts, open_=100, high=101, low=99):
            return {"timestamp": ts, "open": open_, "high": high, "low": low, "close": 100}

        def place(self, action, price_type, **levels):
            data = {
                "symbol": "ZEEL",
                "exchange": "NSE",
                "action": action,
                "quantity": 10,
                "price_type": price_type,
                "product": "MIS",
                **levels,
            }
            ok, response, _ = OrderManager(USER).place_order(data, prefetched_quote=self.quote())
            assert ok, response
            return response["orderid"]

        def look(self):
            self.now += 600
            ExecutionEngine().check_and_execute_pending_orders()
            db_session.expire_all()

    m = Market()
    m.bars = []
    monkeypatch.setattr(  # inside market hours, whenever the suite runs
        "broker.stock_simulator.api.expiry_reference.expiry_reference_now",
        lambda: datetime(2026, 8, 18, 11, 0),
    )
    monkeypatch.setattr(replay_range, "replay_now", lambda: m.now)
    monkeypatch.setattr(replay_range, "_bars", lambda *a: m.bars)
    monkeypatch.setattr(replay_range, "_book", lambda p: (float(p) - 0.5, float(p) + 0.5))
    monkeypatch.setattr(ExecutionEngine, "_fetch_quote", m.quote)
    monkeypatch.setattr(
        ExecutionEngine, "_fetch_quotes_batch", lambda self, s: {k: m.quote() for k in s}
    )
    _wipe()
    FundManager(USER).initialize_funds()
    yield m
    _wipe()


def _order(orderid):
    return SandboxOrders.query.filter_by(orderid=orderid).one()


@pytest.mark.parametrize(
    "action, price_type, levels, bar, filled_at",
    [
        ("SELL", "SL-M", {"trigger_price": 90}, {"low": 80}, "89.5"),
        ("SELL", "SL-M", {"trigger_price": 90}, {"open_": 85, "low": 80}, "84.5"),  # gapped past
        ("BUY", "SL-M", {"trigger_price": 110}, {"high": 120}, "110.5"),
        ("BUY", "LIMIT", {"price": 90}, {"low": 80}, 90),
        ("SELL", "LIMIT", {"price": 110}, {"high": 120}, 110),
    ],
)
def test_a_level_crossed_inside_a_bar_fills(market, action, price_type, levels, bar, filled_at):
    orderid = market.place(action, price_type, **levels)
    market.bars = [market.bar(PLACED + 60, **bar)]

    market.look()

    assert _order(orderid).order_status == "complete"
    assert _order(orderid).average_price == Decimal(filled_at)


def test_a_limit_is_not_filled_by_the_bar_it_was_placed_in(market):
    orderid = market.place("BUY", "LIMIT", price=90)
    market.bars = [market.bar(PLACED - 30, low=80), market.bar(PLACED + 60)]

    market.look()

    assert _order(orderid).order_status == "open"


@pytest.mark.parametrize(
    "action, trigger, bar, filled_at",
    [
        ("SELL", 90, {"low": 80}, "89.5"),
        ("BUY", 110, {"high": 120}, "110.5"),
        # an open already past the trigger is the worse price, never a better one
        ("SELL", 90, {"open_": 85, "low": 80}, "84.5"),
    ],
)
def test_a_stop_is_judged_on_the_bar_it_was_placed_in(market, action, trigger, bar, filled_at):
    """Trade: when in the minute the range traded is unknown, so a stop takes it as after placement."""
    orderid = market.place(action, "SL-M", trigger_price=trigger)
    market.bars = [market.bar(PLACED - 30, **bar)]

    market.look()

    assert _order(orderid).average_price == Decimal(filled_at)


def test_a_stop_is_not_judged_on_the_bar_before_the_one_it_was_placed_in(market):
    orderid = market.place("SELL", "SL-M", trigger_price=90)
    market.bars = [market.bar(PLACED - 60, low=80)]

    market.look()

    assert _order(orderid).order_status == "trigger pending"


def _restart():
    """What a new process starts with: nothing in memory, the stored marks."""
    replay_range._since.clear()
    replay_range._restored = False
    replay_range._swept_minute = None


@pytest.mark.parametrize("modified", [False, True])
def test_a_level_crossed_while_the_app_was_down_fills_after_a_restart(market, modified):
    orderid = market.place("SELL", "SL-M", trigger_price=90)
    market.look()  # resting and swept
    if modified:  # stored again under its new terms
        ok, response, _ = OrderManager(USER).modify_order(orderid, {"trigger_price": 85})
        assert ok, response
        market.look()
    _restart()
    market.bars = [market.bar(market.now + 60, low=80)]

    market.look()

    assert _order(orderid).order_status == "complete"
    market.look()
    assert SandboxReplayMark.query.filter_by(key=orderid).count() == 0  # none left behind


def test_a_modified_order_is_not_filled_by_bars_from_before_the_change(market):
    orderid = market.place("BUY", "LIMIT", price=70)
    market.bars = [market.bar(PLACED + 60, low=80)]
    order = _order(orderid)
    order.price = Decimal("90")
    db_session.commit()

    market.look()

    assert _order(orderid).order_status == "open"


def test_a_triggered_stop_limit_waits_for_a_later_bar_to_reach_its_limit(market):
    orderid = market.place("SELL", "SL", trigger_price=90, price=89)
    market.bars = [
        market.bar(PLACED + 60, open_=85, high=101, low=80),  # gapped under the limit
    ]
    market.ltp = 85  # still under the limit, so only a later bar can fill it

    market.look()
    assert _order(orderid).order_status == "open"

    market.bars.append(market.bar(PLACED + 120, high=95))
    market.look()
    assert _order(orderid).average_price == Decimal("89")


def test_a_stop_limit_released_by_a_quote_is_not_filled_by_bars_from_before(market):
    orderid = market.place("BUY", "SL", trigger_price=105, price=106)
    market.bars = [market.bar(PLACED + 60)]  # traded at the limit before the trigger
    market.ltp = 110  # a quote releases it above the limit

    ExecutionEngine()._process_order(_order(orderid), {"ltp": 110})
    db_session.expire_all()
    market.look()

    assert _order(orderid).order_status == "open"


def test_a_bar_later_than_the_replay_clock_does_not_fill(market):
    orderid = market.place("BUY", "LIMIT", price=90)
    market.bars = [market.bar(PLACED + 9000, low=80)]

    market.look()

    assert _order(orderid).order_status == "open"


def test_an_open_stop_market_is_a_market_order_not_waiting_on_its_trigger_again(market):
    orderid = market.place("SELL", "SL-M", trigger_price=90)
    order = _order(orderid)
    order.order_status = "open"  # trigger met, nothing to take then
    db_session.commit()

    market.look()  # the price is back above the trigger

    assert _order(orderid).average_price == Decimal("100")


def test_resting_orders_fill_in_the_order_their_levels_traded(market, monkeypatch):
    """A stop and a target met between two looks fill by bar time, not by table order."""
    target = market.place("BUY", "LIMIT", price=90)
    stop = market.place("BUY", "SL-M", trigger_price=110)
    market.look()
    seen = []
    real = ExecutionEngine._process_order

    def record(self, order, quote):
        seen.append(order.orderid)
        return real(self, order, quote)

    monkeypatch.setattr(ExecutionEngine, "_process_order", record)
    market.bars = [
        market.bar(market.now + 60, high=111),
        market.bar(market.now + 120, low=89),
    ]
    market.look()

    assert [o for o in seen if o in (stop, target)][:2] == [stop, target]


def test_mis_order_does_not_fill_from_a_bar_past_square_off(market):
    market.now = replay_range.IST.localize(datetime(2026, 8, 18, 15, 5)).timestamp()
    orderid = market.place("BUY", "LIMIT", price=90)
    market.look()
    cut = replay_range.IST.localize(datetime(2026, 8, 18, 15, 15)).timestamp()
    market.bars = [market.bar(cut, low=89)]
    market.now = cut
    market.look()

    assert _order(orderid).order_status == "open"


def _gtt(market, **levels):
    """A BUY GTT on ZEEL (a BUY needs no holdings)."""
    data = {"symbol": "ZEEL", "exchange": "NSE", "action": "BUY", "product": "CNC", "quantity": 10}
    data["trigger_type"] = "OCO" if len(levels) > 2 else "SINGLE"
    ok, response, _ = GTTManager(USER).place_gtt({**data, **levels}, last_price=market.ltp)
    assert ok, response
    return response["trigger_id"]


def _fired(gtt_id):
    db_session.expire_all()
    legs = SandboxGTTLeg.query.filter_by(gtt_id=gtt_id, leg_status="triggered").all()
    return [(_order(leg.triggered_order_id), float(leg.trigger_price)) for leg in legs]


def test_a_gtt_crossed_inside_a_bar_fires_at_the_touched_price(market):
    gtt_id = _gtt(market, triggerprice_sl=90, price=95)
    market.bars = [market.bar(PLACED - 30, low=80)]
    market.look()
    assert _fired(gtt_id) == []  # that bar started before the GTT rested

    market.bars = [market.bar(PLACED + 660, low=80)]
    market.look()

    [(order, _level)] = _fired(gtt_id)
    assert order.order_status == "complete"
    assert order.average_price <= Decimal("95")


def test_a_gtt_stop_is_judged_on_the_bar_it_was_placed_in(market):
    # SINGLE BUY above the market: a stop
    gtt_id = _gtt(market, triggerprice_sl=110, price=115)
    market.bars = [market.bar(PLACED - 30, high=120)]

    market.look()

    [(order, _level)] = _fired(gtt_id)
    assert order.order_status == "complete"


def test_a_gtt_crossed_while_the_app_was_down_fires_after_a_restart(market):
    gtt_id = _gtt(market, triggerprice_sl=90, price=95)
    _restart()
    market.bars = [market.bar(market.now + 60, low=80)]

    market.look()

    [(order, _level)] = _fired(gtt_id)
    assert order.order_status == "complete"


@pytest.mark.parametrize("after_expiry", [False, True])
def test_a_jump_past_a_gtt_expiry_fires_only_what_traded_before_it(market, monkeypatch, after_expiry):
    gtt_id = _gtt(market, triggerprice_sl=90, price=95)
    gtt = SandboxGTT.query.filter_by(gtt_id=gtt_id).one()
    gtt.replay_run_id = "run-1"
    gtt.expires_at = datetime.fromtimestamp(PLACED + 300, replay_range.IST).replace(tzinfo=None)
    db_session.commit()
    monkeypatch.setattr("sandbox.replay_pass._current_run_id", lambda: "run-1")
    monkeypatch.setattr(  # the replay clock, past the expiry
        "broker.stock_simulator.api.expiry_reference.expiry_reference_now",
        lambda: datetime.fromtimestamp(PLACED + 600, replay_range.IST),
    )
    market.now = PLACED + 600
    market.bars = [market.bar(PLACED + (360 if after_expiry else 60), low=80)]

    expire_due_gtts()  # the upkeep thread may run before the engine

    assert SandboxGTT.query.filter_by(gtt_id=gtt_id).one().gtt_status == ("expired" if after_expiry else "triggered")


def test_a_level_of_a_finished_day_fires_and_is_booked_to_that_day(market):
    """The clock went into the next day before anyone looked."""
    gtt_id = _gtt(market, triggerprice_sl=90, price=95)
    market.bars = [market.bar(PLACED + 60, low=80)]
    market.now = PLACED + 86400

    market.look()

    [(order, _level)] = _fired(gtt_id)
    assert order.order_status == "complete"
    [trade] = SandboxTrades.query.filter_by(user_id=USER).all()
    assert trade.broker_timestamp == datetime.fromtimestamp(PLACED + 60, replay_range.IST).replace(tzinfo=None)


def test_a_fired_gtt_limit_is_filled_by_a_later_bar(market):
    gtt_id = _gtt(market, triggerprice_sl=90, price=85)
    market.bars = [market.bar(PLACED + 60, low=88), market.bar(PLACED + 120, low=80)]

    market.look()
    market.look()

    [(order, _level)] = _fired(gtt_id)
    assert order.average_price == Decimal("85")


def test_an_oco_fires_the_leg_a_bar_reached_first(market):
    gtt_id = _gtt(market, triggerprice_sl=90, stoploss=95, triggerprice_tg=110, target=111)
    market.bars = [market.bar(PLACED + 60, high=120), market.bar(PLACED + 120, low=80)]

    market.look()

    assert [level for _child, level in _fired(gtt_id)] == [110.0]


def test_a_tick_is_judged_after_the_bars_completed_before_it(market):
    gtt_id = _gtt(market, triggerprice_sl=90, stoploss=95, triggerprice_tg=110, target=111)
    market.bars = [market.bar(PLACED + 60, low=89), market.bar(PLACED + 120, high=111)]
    market.now = PLACED + 180
    engine = WebSocketExecutionEngine()
    engine._running = True
    with engine._lock:
        engine._pending_gtt_index["NSE:ZEEL"] = [
            leg.id for leg in SandboxGTT.query.filter_by(gtt_id=gtt_id).one().legs
        ]

    engine._on_market_data({"symbol": "ZEEL", "exchange": "NSE", "data": {"ltp": 111}})

    assert [level for _child, level in _fired(gtt_id)] == [90.0]


def test_catch_up_fires_no_gtt_on_a_stale_price(market):
    gtt_id = _gtt(market, triggerprice_sl=90, stoploss=95, triggerprice_tg=110, target=111)
    market.ltp, market.stale = 112, True

    catch_up_gtts()

    assert _fired(gtt_id) == []


def test_catch_up_fills_the_leg_a_bar_reached_before_the_quote(market):
    gtt_id = _gtt(market, triggerprice_sl=90, stoploss=95, triggerprice_tg=110, target=111)
    market.bars = [market.bar(PLACED + 60, low=89)]
    market.now, market.ltp = PLACED + 180, 112

    catch_up_gtts()

    assert [level for _child, level in _fired(gtt_id)] == [90.0]


def test_a_refused_gtt_fire_is_not_retried_from_the_same_bar(market, monkeypatch):
    gtt_id = _gtt(market, triggerprice_sl=90, price=95)
    market.bars = [market.bar(PLACED + 60, low=80)]
    with monkeypatch.context() as patch:
        patch.setattr(OrderManager, "place_order", lambda *a, **k: (False, {"message": "no"}, 400))
        market.look()

    market.look()  # the quote is 100 and nothing has touched 90 since the refusal

    assert _fired(gtt_id) == []


@pytest.mark.parametrize(
    "price_type, levels, filled_at",
    [
        ("LIMIT", {"price": 90}, 90),
        ("SL-M", {"trigger_price": 110}, "110.5"),
    ],
)
def test_a_bar_fill_is_not_sized_or_priced_against_the_book_of_now(
    market, monkeypatch, price_type, levels, filled_at
):
    """The recorded book is the one at the replay clock, after the bar that reached the level."""
    from sandbox import depth_fill

    depth_fill.reset()
    book = {"bids": [{"price": 99, "quantity": 3}], "asks": [{"price": 101, "quantity": 3}]}
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: book)
    orderid = market.place("BUY", price_type, **levels)
    market.bars = [market.bar(PLACED + 60, high=120, low=80)]

    market.look()

    order = _order(orderid)
    assert (order.order_status, order.filled_quantity) == ("complete", 10)
    assert order.average_price == Decimal(str(filled_at))
    depth_fill.reset()


def test_a_bar_of_an_untraded_strike_fills_nothing(market, monkeypatch):
    """Trade D685: the flat bars of a strike with no day volume are not prints."""
    market.stale = True
    bar = market.bar(PLACED + 60, low=80, high=120) | {"untraded": True}
    monkeypatch.setattr(replay_range, "_bars", REAL_BARS)
    key = SimpleNamespace(query=SimpleNamespace(first=lambda: SimpleNamespace(api_key_encrypted="k")))
    monkeypatch.setattr("database.auth_db.ApiKeys", key)
    monkeypatch.setattr("database.auth_db.decrypt_token", lambda value: value)
    monkeypatch.setattr("services.history_service.get_history", lambda *a, **k: (True, {"data": [bar]}, 200))
    orderids = [market.place("BUY", "LIMIT", price=90), market.place("BUY", "SL-M", trigger_price=110)]
    market.look()
    statuses = {o.order_status for o in SandboxOrders.query.filter(SandboxOrders.orderid.in_(orderids))}
    assert statuses == {"open", "trigger pending"}


@pytest.mark.parametrize("action, levels", [("SELL", (110, 90)), ("BUY", (90, 110))])
def test_a_bar_holding_both_exits_judges_the_stop_first(market, monkeypatch, action, levels):
    """One bar reaches a target and a stop: which traded first is unknown, so the stop (the worse fill) goes
    first, whichever was placed first. The GTT OCO rule, for two plain orders."""
    target_price, stop_trigger = levels
    target = market.place(action, "LIMIT", price=target_price)
    stop = market.place(action, "SL-M", trigger_price=stop_trigger)
    market.look()
    seen = []
    real = ExecutionEngine._process_order
    monkeypatch.setattr(
        ExecutionEngine, "_process_order",
        lambda self, order, quote: (seen.append(order.orderid), real(self, order, quote))[1],
    )
    market.bars = [market.bar(market.now + 60, high=111, low=89)]
    market.look()

    assert [o for o in seen if o in (stop, target)][:2] == [stop, target]


def test_a_bar_holding_both_exits_of_held_shares_takes_the_stop(market):
    """Only one of them can sell the shares: it was the target (placed first), a profit no tape showed."""
    market.place("BUY", "MARKET", product="CNC")
    target = market.place("SELL", "LIMIT", price=110, product="CNC")
    stop = market.place("SELL", "SL-M", trigger_price=90, product="CNC")
    market.look()
    market.bars = [market.bar(market.now + 60, high=111, low=89)]
    market.look()

    assert _order(stop).average_price == Decimal("89.5")
    assert _order(target).order_status == "rejected"


def test_an_exit_the_bar_opened_past_goes_before_the_stop(market):
    target = market.place("SELL", "LIMIT", price=110)
    stop = market.place("SELL", "SL-M", trigger_price=90)
    market.look()
    seen = []
    real = ExecutionEngine._execute_order
    market.bars = [market.bar(market.now + 60, open_=112, high=113, low=89)]
    ExecutionEngine._execute_order = lambda self, o, p: (seen.append(o.orderid), real(self, o, p))[1]
    try:
        market.look()
    finally:
        ExecutionEngine._execute_order = real

    assert seen[:2] == [target, stop]


def test_a_released_stop_limit_still_goes_before_the_target(market):
    """Its trigger traded, its limit (89) rests: a bar rising to 111 reaches 89 first, and it is the stop."""
    market.place("BUY", "MARKET", product="CNC")
    target = market.place("SELL", "LIMIT", price=110, product="CNC")
    stop = market.place("SELL", "SL", trigger_price=90, price=89, product="CNC")
    market.look()
    market.bars = [market.bar(market.now + 60, open_=88, high=88, low=85)]
    market.ltp = 86
    market.look()
    assert _order(stop).order_status == "open"  # triggered, limit not reached
    market.bars.append(market.bar(market.now + 60, open_=86, high=111, low=86))
    market.look()

    assert _order(stop).order_status == "complete"
    assert _order(target).order_status == "rejected"


def test_a_bars_fill_is_stamped_at_the_bar_however_late_the_engine_looks(market):
    """Trade: the books of one replayed day must not depend on how often the engine looked."""
    orderid = market.place("BUY", "LIMIT", price=90)
    market.bars = [market.bar(PLACED + 60, low=80)]
    market.now = PLACED + 3000

    market.look()

    fill = SandboxTrades.query.filter_by(orderid=orderid).one()
    assert fill.broker_timestamp == datetime.fromtimestamp(PLACED + 60, replay_range.IST).replace(tzinfo=None)


def test_a_late_square_off_is_priced_at_the_cut_off(market):
    """Trade: a step or a jump past 15:15 closes as of 15:15, at the price that minute opened with."""
    market.place("BUY", "MARKET")
    position = SandboxPositions.query.filter_by(user_id=USER).one()
    SandboxTrades.query.filter_by(user_id=USER).update({"broker_timestamp": datetime(2026, 8, 18, 11, 0)})
    db_session.commit()
    due = replay_range.IST.localize(datetime(2026, 8, 18, 15, 15))
    at = int(due.timestamp())
    market.bars = [market.bar(at - 60, open_=101), market.bar(at, open_=107), market.bar(at + 60, open_=130)]

    when, quote = SquareOffManager()._replay_cutoff_close(position, due.replace(hour=15, minute=25))

    assert (when, quote["ltp"]) == (due, 107)


@pytest.mark.parametrize("placed, over", [((15, 10), True), ((15, 20), False)])
def test_a_resting_mis_order_is_over_at_the_cut_off(placed, over):
    """Trade: whichever engine looks first after 15:15, an order resting since before it does not fill."""
    order = SimpleNamespace(exchange="NSE", broker_timestamp=datetime(2026, 8, 18, *placed))
    now = replay_range.IST.localize(datetime(2026, 8, 18, 15, 30))

    assert SquareOffManager().resting_past_cutoff(order, now) is over
