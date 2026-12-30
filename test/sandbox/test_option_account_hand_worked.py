"""NIFTY option paper accounting against numbers worked out by hand.

Fake quotes, temporary database, the market clock held at a fixed instant.

Rules the expected figures come from:

* A MARKET order buys at the ask and sells at the bid; a LIMIT/SL takes the other side within its
  limit on arrival and fills at its limit once resting; an SL-M takes the other side.
* Charges on 2026-06-01, per fill (Trade's broker_charges/presets.json and sandbox/charges.py):
  brokerage Rs 20 an order; STT 0.15% of premium on a sell, and on the intrinsic value of a long
  option exercised at expiry, to the rupee; NSE 0.03553% of premium, billed as 0.03503% and
  0.0005% each to the paisa (D814); SEBI Rs 10 a crore; stamp 0.003% of a buy, to the rupee;
  GST 18% of brokerage + exchange + SEBI.
* Margin (sandbox/margin_rule.py, D840, D677): a long option costs its premium; a short index
  option the larger of strike x quantity / 16 and premium + 11.3% (over 9 months: 22.7%) of
  (strike notional + premium), plus 2% of strike notional on its expiry day. No hedge offset.
* Always: cash + used margin = capital + realized P&L - charges.
"""

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
import pytz

from database.sandbox_db import (
    SandboxDailyPnL,
    SandboxDayFigures,
    SandboxFunds,
    SandboxFundsDay,
    SandboxOrders,
    SandboxPositions,
    SandboxTrades,
    db_session,
    init_db,
    set_configs,
)
from sandbox import depth_fill, session_boundary
from sandbox import execution_engine as ee
from sandbox import fund_manager as fm_mod
from sandbox import order_manager as om_mod
from sandbox import position_manager as pm_mod
from sandbox import squareoff_manager as so_mod
from sandbox.charges import default_config_values

USER = "hand-worked-user"
IST = pytz.timezone("Asia/Kolkata")
LOT = 65
CAPITAL = Decimal("10000000.00")
CE = "NIFTY30JUN2624000CE"
HEDGE = "NIFTY30JUN2624500CE"
FAR = "NIFTY30DEC2726000CE"


def D(value):
    return Decimal(value)


def _info(symbol, exchange):
    strike = float(re.search(r"\d{2}[A-Z]{3}\d{2}(\d+)[CP]E$", symbol).group(1))
    return SimpleNamespace(strike=strike, lotsize=LOT, contract_value=1.0, tick_size=0.05)


@pytest.fixture
def om(monkeypatch):
    init_db()
    set_configs(
        {
            **default_config_values(),
            "option_buy_leverage": "1",
            "option_sell_notional_leverage": "16",
        }
    )
    clock = SimpleNamespace(now=IST.localize(datetime(2026, 6, 1, 11, 0)))
    for target in (
        "broker.stock_simulator.api.expiry_reference.expiry_reference_now",
        "sandbox.squareoff_manager.expiry_reference_now",
    ):
        monkeypatch.setattr(target, lambda *a, **k: clock.now)
    monkeypatch.setattr(session_boundary, "market_closed", lambda *a: False)
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: None)
    depth_fill.reset()
    for module in (om_mod, fm_mod, ee, pm_mod):
        monkeypatch.setattr(module, "get_symbol_info", _info)
    monkeypatch.setattr("database.token_db.get_symbol_info", _info)
    _wipe()
    manager = om_mod.OrderManager(USER)
    manager.fund_manager.initialize_funds()
    manager.clock = clock
    yield manager
    _wipe()


def _wipe():
    db_session.rollback()
    for model in (
        SandboxOrders,
        SandboxPositions,
        SandboxFunds,
        SandboxFundsDay,
        SandboxDayFigures,
        SandboxDailyPnL,
        SandboxTrades,
    ):
        model.query.filter_by(user_id=USER).delete()
    db_session.commit()


def _quote(ltp):
    """A book half a rupee either side of the last price."""
    return {"ltp": float(ltp), "bid": float(ltp) - 0.5, "ask": float(ltp) + 0.5}


def _place(om, action, quantity, ltp, price_type="MARKET", price=None, trigger=None, symbol=CE, product="NRML"):
    ok, body, _ = om.place_order(
        {
            "symbol": symbol,
            "exchange": "NFO",
            "action": action,
            "quantity": quantity,
            "price": price,
            "trigger_price": trigger,
            "price_type": price_type,
            "product": product,
        },
        prefetched_quote=_quote(ltp),
    )
    assert ok, body
    return body["orderid"]


def _tick(orderid, ltp):
    order = SandboxOrders.query.filter_by(orderid=orderid).populate_existing().one()
    ee.ExecutionEngine()._process_order(order, _quote(ltp))


def _funds():
    db_session.expire_all()
    return SandboxFunds.query.filter_by(user_id=USER).one()


def _trade(orderid):
    return SandboxTrades.query.filter_by(orderid=orderid).one()


def _position(symbol=CE):
    db_session.expire_all()
    return SandboxPositions.query.filter_by(user_id=USER, symbol=symbol).one()


def _check(used, realized, charges):
    """The account as worked by hand, to the paisa."""
    funds = _funds()
    assert funds.used_margin == D(used)
    assert funds.realized_pnl == D(realized)
    assert funds.total_charges == D(charges)
    assert funds.available_balance == CAPITAL + D(realized) - D(charges) - D(used)


def test_long_option_adds_partial_close_flip_and_cover(om):
    # BUY 130 at ask 100.50, value 13065.00: exch 4.58+0.07, sebi 0.01, stamp 0.39->0,
    # gst 18% x 24.66 = 4.44 -> 20 + 4.65 + 0.01 + 4.44 = 29.10
    first = _place(om, "BUY", 130, 100)
    assert _trade(first).price == D("100.50")
    assert _trade(first).total_charges == D("29.10")
    _check("13065.00", 0, "29.10")

    # BUY 65 at 130.50, value 8482.50: exch 2.97+0.04, sebi 0.01, gst 18% x 23.02 = 4.14
    # -> 27.16. Average (13065.00 + 8482.50) / 195 = 110.50
    second = _place(om, "BUY", 65, 130)
    assert _trade(second).total_charges == D("27.16")
    assert _position().average_price == D("110.50")
    _check("21547.50", 0, "56.26")

    # SELL 65 at bid 139.50, value 9067.50: stt 13.60->14, exch 3.18+0.05, sebi 0.01,
    # gst 18% x 23.24 = 4.18 -> 41.42. P&L 29.00 x 65 = 1885; a third of the premium comes back
    third = _place(om, "SELL", 65, 140)
    assert _trade(third).price == D("139.50")
    assert _trade(third).total_charges == D("41.42")
    _check("14365.00", "1885.00", "97.68")
    assert _funds().unrealized_pnl == D("3770.00")  # (139.50 - 110.50) x 130 left

    # SELL 195 at 89.50 (value 17452.50): stt 26.18->26, exch 6.11+0.09, sebi 0.02,
    # gst 18% x 26.22 = 4.72 -> 56.94. Closes 130 at -21.00 = -2730 and opens 65 short, whose
    # margin is on the LTP 90: 5850 + 11.3% x (1560000 + 5850) = 182791.05
    flip = _place(om, "SELL", 195, 90)
    assert _trade(flip).total_charges == D("56.94")
    assert (_position().quantity, _position().average_price) == (-65, D("89.50"))
    _check("182791.05", "-845.00", "154.62")

    # BUY 65 at 60.50 (value 3932.50): exch 1.38+0.02, sebi 0.00, gst 18% x 21.40 = 3.85
    # -> 25.25. P&L 29.00 x 65 = 1885
    cover = _place(om, "BUY", 65, 60)
    assert _trade(cover).total_charges == D("25.25")
    # realized = sold 9067.50 + 17452.50 less bought 13065.00 + 8482.50 + 3932.50
    _check(0, "1040.00", "179.87")
    assert _funds().unrealized_pnl == 0


@pytest.mark.parametrize(
    ("price_type", "price", "trigger", "place_at", "tick_at", "fill", "held_waiting"),
    [
        # marketable on arrival: takes the ask, not its limit
        ("LIMIT", 105, None, 100, None, "100.50", None),
        # resting: fills at its limit when the last price crosses it
        ("LIMIT", 95, None, 100, 94, "95.00", "6175.00"),
        # stop-limit: triggered at 111, takes the ask 111.50 within 112
        ("SL", 112, 110, 100, 111, "111.50", "7150.00"),
        # stop-market gapping through its trigger: pays the ask where the market is
        ("SL-M", None, 110, 100, 130, "130.50", "7150.00"),
    ],
)
def test_a_long_option_costs_the_premium_it_filled_at(
    om, price_type, price, trigger, place_at, tick_at, fill, held_waiting
):
    orderid = _place(om, "BUY", LOT, place_at, price_type, price, trigger)
    if tick_at:
        assert _funds().used_margin == D(held_waiting)  # reserved on limit or trigger
        _tick(orderid, tick_at)
    assert _trade(orderid).price == D(fill)
    funds = _funds()
    assert funds.used_margin == D(fill) * LOT
    assert _position().margin_blocked == D(fill) * LOT
    assert funds.available_balance + funds.used_margin == CAPITAL - funds.total_charges


def test_a_stop_exit_sells_at_the_bid(om):
    _place(om, "BUY", LOT, 100)
    stop = _place(om, "SELL", LOT, 100, "SL-M", trigger=90)
    _tick(stop, 89)
    assert _trade(stop).price == D("88.50")
    assert _funds().realized_pnl == D("-780.00")  # (88.50 - 100.50) x 65
    assert _funds().used_margin == 0


def test_a_hedge_offsets_nothing_and_releases_leg_by_leg(om):
    # long 24500 CE at 40.50: 2632.50; short 24000 CE on LTP 90: 182791.05
    _place(om, "BUY", LOT, 40, symbol=HEDGE)
    _place(om, "SELL", LOT, 90)
    assert _funds().used_margin == D("2632.50") + D("182791.05")
    _place(om, "BUY", LOT, 90)
    assert _funds().used_margin == D("2632.50")


def test_part_covering_a_short_releases_its_share(om):
    # 130 short on LTP 90: 11700 + 11.3% x (3120000 + 11700) = 365582.10
    _place(om, "SELL", 130, 90)
    assert _funds().used_margin == D("365582.10")
    _place(om, "BUY", LOT, 90)
    assert _funds().used_margin == D("182791.05")


def test_a_long_dated_short_takes_the_higher_floor(om):
    # 18 months out, LTP 500: 32500 + 22.7% x (26000 x 65 + 32500) = 423507.50
    _place(om, "SELL", LOT, 500, symbol=FAR)
    assert _funds().used_margin == D("423507.50")


def test_a_short_sold_on_its_expiry_day_adds_two_percent(om):
    om.clock.now = IST.localize(datetime(2026, 6, 30, 11, 0))
    # 182791.05 + 2% x 1560000 = 213991.05
    _place(om, "SELL", LOT, 90)
    assert _funds().used_margin == D("213991.05")


@pytest.mark.parametrize(
    ("action", "settle", "realized", "exercise_stt"),
    [
        # long ITM: (500 - 100.50) x 65; STT 0.15% x 32500 = 48.75 -> 49
        ("BUY", "500", "25967.50", "49.00"),
        ("BUY", "0", "-6532.50", "0.00"),  # long OTM: the premium is lost, no STT
        # short ITM sold at 99.50: (99.50 - 500) x 65; the writer pays no exercise STT
        ("SELL", "500", "-26032.50", "0.00"),
        ("SELL", "0", "6467.50", "0.00"),
    ],
)
def test_expiry_settles_at_intrinsic(om, monkeypatch, action, settle, realized, exercise_stt):
    orderid = _place(om, action, LOT, 100)
    entry = _trade(orderid).total_charges
    # BUY 6532.50: exch 2.29+0.03, sebi 0.01, gst 4.02 -> 26.35
    # SELL 6467.50: stt 9.70->10, exch 2.27+0.03, sebi 0.01, gst 4.02 -> 36.33
    assert entry == D("26.35" if action == "BUY" else "36.33")
    om.clock.now = IST.localize(datetime(2026, 6, 30, 16, 0))
    monkeypatch.setattr(pm_mod, "_simulator_index_intrinsic", lambda symbol: D(settle))
    assert pm_mod.settle_expired_position(_position())
    _check(0, realized, entry + D(exercise_stt))
    assert _position().quantity == 0
    assert _funds().unrealized_pnl == 0


def test_a_new_day_keeps_the_book_and_restarts_the_day_figures(om):
    _place(om, "BUY", 130, 100)
    _place(om, "SELL", LOT, 120)  # (119.50 - 100.50) x 65 = 1235
    manager = om.fund_manager
    assert manager.get_funds()["today_realized_pnl"] == 1235.0
    # two days pass: everything booked so far is an earlier session's
    for trade in SandboxTrades.query.filter_by(user_id=USER):
        trade.trade_timestamp -= timedelta(days=2)
    for row in SandboxFundsDay.query.filter_by(user_id=USER):
        row.day -= timedelta(days=2)
    db_session.commit()
    funds = manager.get_funds()
    assert funds["today_realized_pnl"] == 0.0
    assert funds["today_charges"] == 0.0
    assert funds["total_realized_pnl"] == 1235.0
    assert funds["utiliseddebits"] == 6532.5
    _place(om, "SELL", LOT, 90)  # (89.50 - 100.50) x 65 = -715, the new day's alone
    funds = manager.get_funds()
    assert funds["today_realized_pnl"] == -715.0
    assert funds["total_realized_pnl"] == 520.0
    assert _position().today_realized_pnl == D("-715.00")
    assert _position().accumulated_realized_pnl == D("520.00")
    assert funds["utiliseddebits"] == 0.0


def test_a_flip_from_short_to_long_holds_the_new_longs_premium(om):
    _place(om, "SELL", LOT, 100)  # sold at 99.50
    _place(om, "BUY", 130, 60)  # bought at 60.50: covers 65, opens 65 long
    assert _funds().used_margin == D("3932.50")  # 60.50 x 65
    assert _funds().realized_pnl == D("2535.00")  # (99.50 - 60.50) x 65


def test_part_fills_hold_the_premium_of_each_part_and_one_contract_note(om, monkeypatch):
    book = {"asks": [{"price": 100.5, "quantity": LOT}], "bids": [{"price": 99.5, "quantity": LOT}]}
    monkeypatch.setattr(depth_fill, "_fetch_depth", lambda *a: book)
    orderid = _place(om, "BUY", 130, 100)
    assert _position().quantity == LOT
    # the filled part's premium 6532.50; the resting 65 keeps the same again
    assert _position().margin_blocked == D("6532.50")
    assert _funds().used_margin == D("13065.00")

    book["asks"] = [{"price": 102.0, "quantity": LOT}]
    depth_fill.reset()
    _tick(orderid, 101.5)
    assert _position().quantity == 130
    assert _funds().used_margin == D("13162.50")  # 100.50 x 65 + 102.00 x 65
    # one note on 13162.50: exch 4.61+0.07, sebi 0.01, gst 18% x 24.69 = 4.44 -> 29.13
    assert _funds().total_charges == D("29.13")
    assert _funds().available_balance == CAPITAL - D("13162.50") - D("29.13")


# The 15:15 MIS square-off and a long that covers a carried short (Trade D743(3), D746(2), D853).
# NIFTY30DEC2726000CE sold at 100 (99.50) NRML; NIFTY30JUN2624500CE bought at 40 (40.50) MIS, both 65.


@pytest.fixture
def desk(om, monkeypatch):
    """The paper account plus one square-off manager, as the scheduler keeps one."""
    om.px = 40
    monkeypatch.setattr(ee.ExecutionEngine, "_fetch_quote", lambda self, s, e: _quote(om.px))
    monkeypatch.setattr(pm_mod, "contract_session_window", _session)
    monkeypatch.setattr(so_mod, "get_effective_session_window", lambda *a: None)
    sweeper, events = so_mod.SquareOffManager(), []
    monkeypatch.setattr("utils.event_bus.bus.publish", events.append)

    def sweep(day, hour, minute, month=6):
        om.clock.now = IST.localize(datetime(2026, month, day, hour, minute))
        events.clear()
        sweeper.check_and_square_off()
        db_session.expire_all()
        return [symbol for e in events for symbol in getattr(e, "held", [])]

    om.sweep = sweep
    return om


def _session(symbol, exchange, day):
    return {"end_ms": int(IST.localize(datetime(day.year, day.month, day.day, 15, 30)).timestamp() * 1000)}


def _open():
    db_session.expire_all()
    return {p.symbol: p.quantity for p in SandboxPositions.query.filter_by(user_id=USER) if p.quantity}


def _hedged(desk, short=FAR):
    _place(desk, "SELL", LOT, 100, symbol=short)
    _place(desk, "BUY", LOT, 40, symbol=HEDGE, product="MIS")


def test_the_square_off_keeps_the_hedge_past_the_close_and_says_so_once_a_day(desk):
    _hedged(desk)

    assert desk.sweep(1, 15, 16) == [HEDGE]
    assert desk.sweep(1, 15, 17) == []  # told already
    assert desk.sweep(1, 15, 31) == []
    assert desk.sweep(2, 10, 0) == [HEDGE]  # still held the next day: said again

    assert _open() == {FAR: -LOT, HEDGE: LOT}
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 2  # no exit was ever sent


def test_the_kept_hedge_is_sold_as_soon_as_the_short_is_bought_back(desk):
    _hedged(desk)
    desk.sweep(1, 15, 16)
    desk.px = 400
    _place(desk, "BUY", LOT, 400, symbol=FAR)

    desk.sweep(1, 15, 20)

    assert _open() == {}
    sold = SandboxOrders.query.filter_by(user_id=USER, symbol=HEDGE, action="SELL").one()
    assert sold.average_price == D("399.50")


def test_a_hedge_expiring_with_its_short_settles_with_it_at_the_close(desk, monkeypatch):
    desk.clock.now = IST.localize(datetime(2026, 6, 30, 11, 0))
    monkeypatch.setattr(pm_mod, "_simulator_index_intrinsic", lambda s: D("600" if s == CE else "100"))
    _hedged(desk, short=CE)

    assert desk.sweep(30, 15, 16) == [HEDGE]
    assert _open() == {CE: -LOT, HEDGE: LOT}
    desk.sweep(30, 15, 31)

    assert _open() == {}
    assert SandboxOrders.query.filter_by(user_id=USER).count() == 2
    # short (99.50 - 600) x 65 = -32532.50; long (100 - 40.50) x 65 = 3867.50
    assert _funds().realized_pnl == D("-28665.00")
    assert _funds().used_margin == 0


@pytest.mark.parametrize("held", [True, False])
def test_the_catch_up_prices_a_released_hedge_today_and_a_missed_square_off_then(desk, monkeypatch, held):
    """A restart after the day turned: the old 15:15 price is only for a long nothing was holding."""
    from sandbox import catch_up_processor as cu

    if held:
        _place(desk, "SELL", LOT, 100, symbol=FAR)
    _place(desk, "BUY", LOT, 40, symbol=HEDGE, product="MIS")
    for trade in SandboxTrades.query.filter_by(user_id=USER):
        trade.trade_timestamp = datetime(2026, 6, 1, 11, 0)
    db_session.commit()
    db_session.query(SandboxPositions).filter_by(user_id=USER, symbol=HEDGE).update(
        {"updated_at": datetime(2026, 6, 1, 5, 30)}
    )
    db_session.commit()
    desk.px, desk.clock.now = 400, IST.localize(datetime(2026, 6, 2, 10, 0))
    if held:
        _place(desk, "BUY", LOT, 400, symbol=FAR)
    monkeypatch.setattr(cu, "_missed_square_off", lambda *a: (datetime(2026, 6, 1, 15, 15), D("60")))

    cu.catch_up_mis_squareoff(only_priced=True)

    assert _open() == {}
    sold = SandboxOrders.query.filter_by(user_id=USER, symbol=HEDGE, action="SELL").one()
    assert sold.average_price == D("399.50" if held else "60.00")


def test_a_square_off_done_late_is_in_the_history_of_the_day_it_was_due(om, monkeypatch):
    """The app was down at 15:15. The loss and the exit's charges are that day's, not nobody's."""
    from sandbox import catch_up_processor as cu

    SandboxDailyPnL.query.filter_by(user_id=USER).delete()
    monkeypatch.setattr(cu, "is_pnl_snapshot_day", lambda day: True)
    _place(om, "BUY", LOT, 40, symbol=HEDGE, product="MIS")  # at 40.50
    day = date.today() - timedelta(days=1)
    then = datetime(day.year, day.month, day.day, 11, 0)
    SandboxTrades.query.filter_by(user_id=USER).update({"trade_timestamp": then})
    SandboxPositions.query.filter_by(user_id=USER).update({"updated_at": then - timedelta(hours=5.5)})
    SandboxDayFigures.query.filter_by(user_id=USER).update({"day": day})
    SandboxFundsDay.query.filter_by(user_id=USER).update({"day": day})
    db_session.commit()
    entry = _funds().total_charges
    monkeypatch.setattr(cu, "_missed_square_off", lambda *a: (then.replace(hour=15, minute=15), D("30")))

    cu.catch_up_mis_squareoff(only_priced=True)

    exit_charges = SandboxTrades.query.filter_by(user_id=USER, action="SELL").one().total_charges
    # 1950 sold: stt 2.93->3, exch 0.68+0.01, sebi 0.00, gst 18% x 20.69 = 3.72
    assert exit_charges == D("27.41")
    _check(0, "-682.50", entry + exit_charges)  # (30 - 40.50) x 65
    figures = SandboxDayFigures.query.filter_by(user_id=USER).populate_existing().all()
    assert [(f.day, f.realized_pnl, f.charges) for f in figures] == [
        (day, D("-682.50"), entry + exit_charges)
    ]
    assert om.fund_manager.get_funds()["today_realized_pnl"] == 0.0
    assert om.fund_manager.get_funds()["today_charges"] == 0.0
    cu.catch_up_daily_pnl_snapshot()  # the login catch-up's next step
    row = SandboxDailyPnL.query.filter_by(user_id=USER, date=day).one()
    assert (row.realized_pnl, row.charges) == (D("-682.50"), entry + exit_charges)


@pytest.mark.parametrize("modify", [False, True])
def test_a_loss_nobody_has_looked_at_is_still_not_spendable(om, monkeypatch, modify):
    """No position book read since the sale: the new order (or a bigger one) marks the book itself."""
    _place(om, "SELL", LOT, 90)  # at 89.50, margin 182791.05
    if modify:  # a resting sell, made a lot bigger after the loss
        resting = _place(om, "SELL", LOT, 90, "LIMIT", 95)
    SandboxFunds.query.filter_by(user_id=USER).update({"available_balance": D("200000.00")})
    db_session.commit()
    monkeypatch.setattr(
        pm_mod.PositionManager,
        "_fetch_quotes_batch",
        lambda self, symbols: {key: {"ltp": 400.0} for key in symbols},
    )
    if modify:
        ok, body, _ = om.modify_order(resting, {"quantity": 2 * LOT})
    else:
        ok, body, _ = om.place_order(
            {"symbol": CE, "exchange": "NFO", "action": "SELL", "quantity": LOT,
             "price_type": "MARKET", "product": "NRML"},
            prefetched_quote=_quote(90),
        )
    # (400 - 89.50) x 65 = 20182.50 lost, so 179817.50 is left for 182791.05
    assert not ok
    assert "20182.50" in body["message"]
    assert _position().pnl == D("-20182.50")
