"""Random order runs on options, futures and cash must leave the paper account adding up.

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
    SandboxFunds,
    SandboxHoldings,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
    set_configs,
)
from sandbox import catch_up_processor, session_boundary
from sandbox import execution_engine as ee
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod
from sandbox import position_manager as pm_mod
from sandbox.charges import CHARGES_ENABLED_KEY
from sandbox.fund_manager import reserved_margin

USER = "random-account-user"
SEEDS = int(os.getenv("SANDBOX_RANDOM_SEEDS", "6"))
LOT = 75
CONTRACTS = ("NIFTY30DEC2724000CE", "NIFTY30DEC2724000PE", "NIFTY30DEC27FUT")
ZERO = Decimal("0")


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
    monkeypatch.setattr(catch_up_processor, "_missed_square_off", lambda p, t: (datetime(2026, 1, 1, 15, 15), None))
    for model in (SandboxOrders, SandboxPositions, SandboxFunds, SandboxTrades, SandboxHoldings):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    return manager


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
        "symbol": symbol, "exchange": "NFO", "action": action, "quantity": LOT * rng.randint(1, 4),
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


def _pending():
    return SandboxOrders.query.filter(
        SandboxOrders.user_id == USER, SandboxOrders.order_status.in_(["open", "trigger pending"])
    ).populate_existing().all()


def _tick(market, orderids):
    for orderid in orderids:
        order = SandboxOrders.query.filter_by(orderid=orderid).populate_existing().first()
        if order.order_status in ("open", "trigger pending"):
            ee.ExecutionEngine()._process_order(order, market.quote(order.symbol))


def _concurrently(market, rng):
    """Two sweeps over the same resting orders while two more orders arrive."""
    orderids = [o.orderid for o in _pending()]
    orders = [_order(rng, market), _order(rng, market)]
    errors = []

    def run(work, *args):
        try:
            work(*args)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)
        finally:
            db_session.remove()

    def place(order):
        om_mod.OrderManager(USER).place_order(order, prefetched_quote=market.quote(order["symbol"]))

    threads = [threading.Thread(target=run, args=(_tick, market, orderids)) for _ in range(2)]
    threads += [threading.Thread(target=run, args=(place, order)) for order in orders]
    db_session.remove()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors and not any(t.is_alive() for t in threads), errors


def _check(where):
    db_session.expire_all()
    funds = SandboxFunds.query.filter_by(user_id=USER).one()
    positions = SandboxPositions.query.filter_by(user_id=USER).all()
    trades = SandboxTrades.query.filter_by(user_id=USER).all()
    cash = funds.available_balance + funds.used_margin
    assert abs(cash - (funds.total_capital + funds.realized_pnl - funds.total_charges)) < Decimal("0.5"), where
    assert funds.used_margin == reserved_margin(USER), where
    assert funds.used_margin >= 0, where
    if not _pending() and not any(p.quantity for p in positions):
        assert funds.used_margin == 0, where
    assert abs(sum((t.total_charges for t in trades), ZERO) - funds.total_charges) < Decimal("0.02"), where
    assert abs(sum((p.pnl for p in positions if p.quantity), ZERO) - funds.unrealized_pnl) < Decimal("0.5"), where
    assert abs(sum((p.accumulated_realized_pnl for p in positions), ZERO) - funds.realized_pnl) < Decimal("0.5"), where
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


@pytest.mark.parametrize("seed", range(SEEDS))
def test_a_random_run_leaves_the_account_adding_up(om, monkeypatch, seed):
    rng = random.Random(seed)
    market = Market(rng)
    monkeypatch.setattr(ee.ExecutionEngine, "_fetch_quote", lambda self, s, e: market.quote(s))
    ops = ["order"] * 8 + ["tick", "cancel", "modify", "close", "expire", "overnight", "together"]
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
            assert pm_mod.settle_expired_position(row)
        elif op == "overnight":  # the app was down: MIS is squared off by the catch-up
            db_session.execute(
                text("UPDATE sandbox_positions SET updated_at = :t WHERE user_id = :u"),
                {"t": datetime.utcnow() - timedelta(days=2), "u": USER},
            )
            db_session.commit()
            catch_up_processor.catch_up_mis_squareoff()
        elif op == "together":
            _concurrently(market, rng)
        _check((seed, step, op))


def test_a_fill_reads_the_position_as_another_thread_left_it(om):
    """A sweep that had the position loaded must not net its fill into that old copy."""
    market = Market(random.Random(0))
    symbol = CONTRACTS[2]
    base = {"symbol": symbol, "exchange": "NFO", "product": "NRML", "quantity": LOT}
    om.place_order({**base, "action": "BUY", "price_type": "MARKET"}, market.quote(symbol))
    om.place_order({**base, "action": "SELL", "price_type": "LIMIT", "price": 210}, market.quote(symbol))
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
