"""Random runs on options and futures (orders, GTTs, expiry, square-off, replays) must leave the paper
account adding up.

Seeded, fake quotes, temporary database. Raise SEEDS for a longer hunt.
"""

import os
import random
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from database.sandbox_db import (
    SandboxDayFigures,
    SandboxFunds,
    SandboxFundsDay,
    SandboxGTT,
    SandboxGTTLeg,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
    set_configs,
)
from sandbox import catch_up_processor, gtt_manager, replay_pass, replay_range, session_boundary
from sandbox import execution_engine as ee
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod
from sandbox import position_manager as pm_mod
from sandbox import squareoff_manager as so_mod
from sandbox.book_day import live_today_figures
from sandbox.charges import CHARGES_ENABLED_KEY
from sandbox.fund_manager import reconcile_margin, reserved_margin

USER = "random-account-user"
SEEDS = int(os.getenv("SANDBOX_RANDOM_SEEDS", "6"))
LOT = 75
CONTRACTS = ("NIFTY30DEC2724000CE", "NIFTY30DEC2724000PE", "NIFTY30DEC27FUT")
ZERO = Decimal("0")
REPLAY_AT = 1740979800.0  # 2025-03-03 11:00 IST


def _info(symbol, exchange):
    return SimpleNamespace(strike=24000.0, lotsize=LOT, contract_value=1.0, tick_size=0.05)


@pytest.fixture
def om(monkeypatch):
    init_db()
    set_configs({CHARGES_ENABLED_KEY: "true"})
    monkeypatch.setattr(session_boundary, "market_closed", lambda *a: False)
    monkeypatch.setattr(om_mod.OrderManager, "_mis_after_square_off_refusal", lambda *a, **k: None)
    for module in (om_mod, fm_mod, ee, pm_mod):
        monkeypatch.setattr(module, "get_symbol_info", _info)
    monkeypatch.setattr("database.token_db.get_symbol_info", _info)
    monkeypatch.setattr(pm_mod, "_simulator_index_intrinsic", lambda symbol: None)
    monkeypatch.setattr(
        catch_up_processor, "_missed_square_off", lambda p, t: (datetime(2026, 1, 1, 15, 15), None)
    )
    # A replay, when a run arms one: its id, its clock on another day, and no recorded bars
    replay = SimpleNamespace(run=None, count=0)
    monkeypatch.setattr(replay_pass, "_current_run_id", lambda: replay.run)
    monkeypatch.setattr(replay_range, "replay_now", lambda: REPLAY_AT if replay.run else None)
    for name in ("sweep_new_bar", "note_resting", "note_gtt"):
        monkeypatch.setattr(replay_range, name, lambda *a, **k: None)
    monkeypatch.setattr("services.strategy_module.replay_end.settle", lambda run_id: None)
    monkeypatch.setattr("services.strategy_module.replay_end.end_expired", lambda *a: None)

    def broker_now(*_a):  # the replay clock while one runs, as under stock_simulator
        at = datetime.fromtimestamp(REPLAY_AT, session_boundary.IST) if replay.run else None
        return at or datetime.now(session_boundary.IST)

    monkeypatch.setattr(
        "broker.stock_simulator.api.expiry_reference.expiry_reference_now", broker_now
    )
    monkeypatch.setattr(
        so_mod, "expiry_reference_now", lambda: broker_now().replace(hour=15, minute=20)
    )
    _wipe()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    manager.replay = replay
    yield manager
    _wipe()  # the suite shares one database


def _wipe():
    db_session.rollback()
    ids = db_session.query(SandboxGTT.gtt_id).filter_by(user_id=USER)
    SandboxGTTLeg.query.filter(SandboxGTTLeg.gtt_id.in_(ids)).delete(synchronize_session=False)
    for model in (
        SandboxGTT,
        SandboxOrders,
        SandboxPositions,
        SandboxFunds,
        SandboxFundsDay,
        SandboxDayFigures,
        SandboxTrades,
        SandboxHoldings,
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


class Market:
    def __init__(self, rng):
        self.rng = rng
        self.price = {symbol: Decimal(200) for symbol in CONTRACTS}

    def move(self):
        for symbol in CONTRACTS:
            step = self.rng.choice([-20, -5, 0, 5, 20])
            self.price[symbol] = max(Decimal(50), self.price[symbol] + step)

    def quote(self, symbol, exchange="NFO"):
        p = self.price[symbol]
        return {"ltp": float(p), "bid": float(p - Decimal("0.5")), "ask": float(p + Decimal("0.5"))}


def _order(rng, market):
    symbol = rng.choice(CONTRACTS)
    price = market.price[symbol]
    action = rng.choice(["BUY", "SELL"])
    sign = 1 if action == "BUY" else -1
    order = {
        "symbol": symbol,
        "exchange": "NFO",
        "action": action,
        "quantity": LOT * rng.randint(1, 4),
        "price_type": rng.choice(["MARKET", "MARKET", "LIMIT", "SL", "SL-M"]),
        "product": rng.choice(["MIS", "NRML"]),
    }
    if order["price_type"] == "LIMIT":
        order["price"] = float(price + rng.choice([-10, 0, 10]))
    if order["price_type"].startswith("SL"):
        order["trigger_price"] = float(price + sign * 10)
        if order["price_type"] == "SL":
            order["price"] = order["trigger_price"] + sign
    return order


def _gtt(rng, market):
    symbol = rng.choice(CONTRACTS)
    price = float(market.price[symbol])
    gtt = {
        "trigger_type": rng.choice(["SINGLE", "OCO"]),
        "symbol": symbol,
        "exchange": "NFO",
        "action": rng.choice(["BUY", "SELL"]),
        "product": rng.choice(["MIS", "NRML"]),
        "quantity": LOT * rng.randint(1, 3),
        "pricetype": rng.choice(["LIMIT", "MARKET"]),
    }
    below, above = price - 10, price + 10
    if gtt["trigger_type"] == "OCO":
        gtt.update(triggerprice_sl=below, triggerprice_tg=above, stoploss=below, target=above)
    else:
        trigger = rng.choice([below, above])
        gtt.update(triggerprice_sl=trigger, price=trigger)
    return gtt, price


def _active_gtts():
    return SandboxGTT.query.filter_by(user_id=USER, gtt_status="active").populate_existing().all()


def _pending():
    return (
        SandboxOrders.query.filter(
            SandboxOrders.user_id == USER,
            SandboxOrders.order_status.in_(["open", "trigger pending"]),
        )
        .populate_existing()
        .all()
    )


def _tick(market, orderids):
    for orderid in orderids:
        order = SandboxOrders.query.filter_by(orderid=orderid).populate_existing().first()
        if order.order_status in ("open", "trigger pending"):
            ee.ExecutionEngine()._process_order(order, market.quote(order.symbol))


def _concurrently(market, rng):
    """Two sweeps over the same resting orders and triggers while two more orders arrive."""
    orderids = [o.orderid for o in _pending()]
    orders = [_order(rng, market), _order(rng, market)]
    errors = []

    def run(work, *args):
        try:
            work(*args)
        except Exception as e:  # noqa: BLE001 - reported after the join
            errors.append(e)
        finally:
            db_session.remove()

    def place(order):
        om_mod.OrderManager(USER).place_order(order, prefetched_quote=market.quote(order["symbol"]))

    threads = [threading.Thread(target=run, args=(_tick, market, orderids)) for _ in range(2)]
    threads += [threading.Thread(target=run, args=(place, order)) for order in orders]
    threads += [
        threading.Thread(target=run, args=(lambda: ee.ExecutionEngine()._check_pending_gtts(),))
        for _ in range(2)
    ]
    db_session.remove()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors and not any(t.is_alive() for t in threads), errors


def _booked():
    db_session.expire_all()
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    return funds.realized_pnl, funds.total_charges


def _check(where, earlier=(ZERO, ZERO)):
    """``earlier``: realized and charges the catch-up booked to earlier days."""
    db_session.expire_all()
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    positions = SandboxPositions.query.filter_by(user_id=USER).all()
    trades = SandboxTrades.query.filter_by(user_id=USER).all()
    cash = funds.available_balance + funds.used_margin
    assert abs(cash - (funds.total_capital + funds.realized_pnl - funds.total_charges)) < Decimal(
        "0.5"
    ), where
    assert funds.used_margin == reserved_margin(USER), where
    assert funds.used_margin >= 0, where
    if not _pending() and not _active_gtts() and not any(p.quantity for p in positions):
        assert funds.used_margin == 0, where
    assert abs(sum((t.total_charges for t in trades), ZERO) - funds.total_charges) < Decimal(
        "0.02"
    ), where
    assert abs(
        sum((p.pnl for p in positions if p.quantity), ZERO) - funds.unrealized_pnl
    ) < Decimal("0.5"), where
    assert abs(
        sum((p.accumulated_realized_pnl for p in positions), ZERO) - funds.realized_pnl
    ) < Decimal("0.5"), where
    for p in positions:  # the trade book and the position book agree
        net = sum(
            t.quantity if t.action == "BUY" else -t.quantity
            for t in trades
            if (t.symbol, t.product) == (p.symbol, p.product)
        )
        assert net == p.quantity, (where, p.symbol, p.product, net, p.quantity)
    for order in SandboxOrders.query.filter_by(user_id=USER, order_status="complete"):
        filled = sum(t.quantity for t in trades if t.orderid == order.orderid)
        assert filled == order.quantity, (where, order.orderid, filled, order.quantity)
    for gtt in SandboxGTT.query.filter_by(user_id=USER):
        assert gtt.gtt_status == "active" or not gtt.margin_blocked, (where, gtt.gtt_status)
    # Nothing a replay booked shows in the live day, and nothing live is missing from it
    replayed = SandboxDayFigures.query.filter(
        SandboxDayFigures.user_id == USER, SandboxDayFigures.day < datetime(2025, 6, 1).date()
    ).all()
    realized, charges = live_today_figures(funds)
    assert abs(
        realized - (funds.realized_pnl - earlier[0] - sum((d.realized_pnl for d in replayed), ZERO))
    ) < Decimal("0.5"), where
    assert abs(
        charges - (funds.total_charges - earlier[1] - sum((d.charges for d in replayed), ZERO))
    ) < Decimal("0.5"), where


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_run_leaves_the_account_adding_up(om, monkeypatch, seed):  # noqa: C901, PLR0912
    rng = random.Random(seed)
    market = Market(rng)
    monkeypatch.setattr(ee.ExecutionEngine, "_fetch_quote", lambda self, s, e: market.quote(s))
    monkeypatch.setattr(
        ee.ExecutionEngine,
        "_fetch_quotes_batch",
        lambda self, symbols: {(s, e): market.quote(s) for s, e in symbols},
    )
    ops = ["order"] * 8 + ["tick", "cancel", "modify", "close", "expire", "overnight", "together"]
    ops += ["gtt"] * 3 + [
        "gtt_tick",
        "gtt_tick",
        "gtt_cancel",
        "gtt_modify",
        "gtt_expire",
        "sweep",
        "replay",
    ]
    earlier = [ZERO, ZERO]
    for step in range(40):
        market.move()
        op = rng.choice(ops)
        pending = _pending()
        held = SandboxPositions.query.filter(
            SandboxPositions.user_id == USER, SandboxPositions.quantity != 0
        ).all()
        if op == "order":
            order = _order(rng, market)
            om.place_order(order, prefetched_quote=market.quote(order["symbol"]))
        elif op == "tick":
            _tick(market, [o.orderid for o in pending])
        elif op == "cancel" and pending:
            om.cancel_order(rng.choice(pending).orderid)
        elif op == "modify" and pending:
            order = rng.choice(pending)
            new = {"quantity": LOT * rng.randint(1, 5)}
            if order.price_type == "LIMIT":
                new["price"] = float(market.price[order.symbol] + rng.choice([-10, 0, 10]))
            om.modify_order(order.orderid, new)
        elif op == "close" and held:  # the square-off's own path
            row = rng.choice(held)
            pm_mod.PositionManager(USER).close_position(row.symbol, row.exchange, row.product)
        elif op == "expire" and held:
            row = rng.choice(held)
            for order in pending:  # nothing rests on a contract that stopped trading
                if order.symbol == row.symbol:
                    om.cancel_order(order.orderid)
            row.ltp = market.price[row.symbol]
            db_session.commit()
            assert pm_mod.settle_expired_position(row) == replay_pass.may_settle_expired(row, replay_pass.current_run_id())
        elif op == "overnight":  # the app was down: MIS is squared off by the catch-up
            db_session.execute(
                text("UPDATE sandbox_positions SET updated_at = :t WHERE user_id = :u"),
                {"t": datetime.utcnow() - timedelta(days=2), "u": USER},
            )
            db_session.commit()
            before = _booked()
            catch_up_processor.catch_up_mis_squareoff()
            earlier = [
                total + now - then
                for total, now, then in zip(earlier, _booked(), before, strict=True)
            ]
        elif op == "together":
            _concurrently(market, rng)
        elif op == "gtt":
            gtt, price = _gtt(rng, market)
            gtt_manager.GTTManager(USER).place_gtt(gtt, price)
        elif op == "gtt_tick":
            ee.ExecutionEngine()._check_pending_gtts()
        elif op == "gtt_cancel" and _active_gtts():
            gtt_manager.GTTManager(USER).cancel_gtt(rng.choice(_active_gtts()).gtt_id)
        elif op == "gtt_modify" and _active_gtts():
            row = rng.choice(_active_gtts())
            price = float(market.price[row.symbol])
            new, _ = _gtt(rng, market)
            new.update(symbol=row.symbol, action=row.legs[0].action, product=row.legs[0].product)
            new["trigger_type"] = "OCO" if row.trigger_type == "two-leg" else "SINGLE"
            new.update(triggerprice_sl=price - 15, price=price - 15)
            new["triggerprice_tg"] = price + 15 if new["trigger_type"] == "OCO" else 0
            gtt_manager.GTTManager(USER).modify_gtt(row.gtt_id, new, price)
        elif op == "gtt_expire" and _active_gtts():
            row = rng.choice(_active_gtts())
            row.expires_at = datetime(2020, 1, 1)
            db_session.commit()
            gtt_manager.expire_due_gtts()
        elif op == "sweep":  # the square-off job, after the square-off time
            so_mod.SquareOffManager().check_and_square_off()
        elif op == "replay":  # arm a replay, or stop the one running; its book is closed at once
            om.replay.count += 1
            om.replay.run = None if om.replay.run else f"run-{om.replay.count}"
            replay_pass.end_previous_pass()
        _check((seed, step, op), earlier)


def test_a_fill_reads_the_position_as_another_thread_left_it(om):
    """A sweep that had the position loaded must not net its fill into that old copy."""
    market = Market(random.Random(0))
    symbol = CONTRACTS[2]
    base = {"symbol": symbol, "exchange": "NFO", "product": "NRML", "quantity": LOT}
    om.place_order({**base, "action": "BUY", "price_type": "MARKET"}, market.quote(symbol))
    om.place_order(
        {**base, "action": "SELL", "price_type": "LIMIT", "price": 210}, market.quote(symbol)
    )
    (resting,) = [o.orderid for o in _pending()]
    loaded = SandboxPositions.query.filter_by(user_id=USER).all()  # this session's copy: 75 long
    assert loaded[0].quantity == LOT

    def buy_elsewhere():
        om_mod.OrderManager(USER).place_order(
            {**base, "action": "BUY", "price_type": "MARKET"}, market.quote(symbol)
        )
        db_session.remove()

    other = threading.Thread(target=buy_elsewhere)
    other.start()
    other.join(30)
    market.price[symbol] = Decimal(215)
    order = SandboxOrders.query.filter_by(orderid=resting).first()
    ee.ExecutionEngine()._process_order(order, market.quote(symbol))
    _check("after the resting sell")
    assert SandboxPositions.query.filter_by(user_id=USER).one().quantity == LOT


def _fire_with(om, monkeypatch, meanwhile, method):
    """Place a GTT and fire it, running ``meanwhile`` in another thread just before ``method``."""
    market = Market(random.Random(0))
    symbol = CONTRACTS[2]
    gtt = {
        "trigger_type": "SINGLE",
        "symbol": symbol,
        "exchange": "NFO",
        "action": "BUY",
        "product": "NRML",
        "quantity": LOT,
        "pricetype": "LIMIT",
        "triggerprice_sl": 190,
        "price": 190,
    }
    assert gtt_manager.GTTManager(USER).place_gtt(gtt, 200)[0]
    ((leg, _),) = [row for row in gtt_manager.get_active_legs() if row[1].user_id == USER]
    original = getattr(om_mod.OrderManager, method)

    def interrupted(self, *args, **kwargs):
        other = threading.Thread(target=lambda: (meanwhile(), db_session.remove()))
        other.start()
        other.join(30)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(om_mod.OrderManager, method, interrupted)
    market.price[symbol] = Decimal(190)
    assert gtt_manager.try_claim_trigger(leg.id)
    assert gtt_manager.fire_leg(leg.id, execution_price=190, quote=market.quote(symbol))
    monkeypatch.setattr(om_mod.OrderManager, method, original)
    _check("after the fire")
    assert (
        SandboxGTT.query.filter_by(user_id=USER).populate_existing().one().gtt_status == "triggered"
    )


def test_a_sweep_during_a_gtt_fire_does_not_take_it_for_a_crashed_one(om, monkeypatch):
    """Two engines scan GTTs: the second one's recovery must leave a fire under way alone."""
    _fire_with(om, monkeypatch, gtt_manager.reclaim_stranded_legs, "place_order")


def test_a_reconcile_during_a_gtt_fire_leaves_its_margin_alone(om, monkeypatch):
    """Another order's fill reconciles while the trigger still holds its margin."""
    _fire_with(om, monkeypatch, lambda: reconcile_margin(USER), "__init__")
