# sandbox/corporate_actions.py
"""
Splits and bonuses on paper delivery shares (Trade D825).

The one place a ratio touches the sandbox. ``sandbox_holdings.split_adjusted_through`` says which
ex-dates a holding already counts; a ratio is applied only to a later ex-date and moves that date in
the same UPDATE, so it lands exactly once. A CNC GTT placed before an ex-date is cancelled: its
trigger is a price of the old share. An action with no known ratio changes nothing and is reported,
so the caller refuses to sell or merge the holding. A live broker adjusts its own holdings; a replay
pass's rows are simulated and left alone.
"""

import math
from datetime import datetime, timedelta
from decimal import Decimal

import pytz
from sqlalchemy import update

from database.sandbox_db import SandboxGTT, SandboxHoldings, SandboxPositions, db_session
from utils.logging import get_logger

logger = get_logger(__name__)

IST = pytz.timezone("Asia/Kolkata")
#: The exchanges whose share symbols the NSE ratio data names. ponytail: a BSE scrip id is taken as
#: the NSE symbol (true for dual-listed companies); map by ISIN if one ever differs.
EXCHANGES = ("NSE", "BSE")
#: With no action, the watermark follows the recorded data this far behind, so the scan stays short
#: and an announcement recorded up to a week late still applies.
LATE_DATA_DAYS = 7


def _actions(symbols, after, through):
    """Trade's ``split_bonus_actions``; a standalone install without Trade has no data: no actions."""
    from broker.stock_simulator.api._trade_path import ensure_trade_integrations_path

    ensure_trade_integrations_path()
    try:
        from trade_integrations.stock_simulator.factor_reads import split_bonus_actions
    except ModuleNotFoundError as e:
        if (e.name or "").split(".")[0] != "trade_integrations":
            raise
        return [], None
    actions, covered = split_bonus_actions(
        symbols, after=after.isoformat(), through=through.isoformat()
    )
    return actions, covered and datetime.fromisoformat(covered).date()


def apply_corporate_actions(user_id, symbol=None, exchange=None) -> dict:
    """Bring a user's holdings (one symbol's, when given) up to date.

    Returns ``{(symbol, exchange): why}`` for each holding that could not be: an unknown ratio, or
    the data could not be read. Commits what it changes, so call it with nothing staged.
    """
    only = {"symbol": symbol, "exchange": exchange} if symbol else {}
    live = {"user_id": user_id, **only}
    holdings = [
        h
        for h in SandboxHoldings.query.filter_by(**live).filter(SandboxHoldings.quantity > 0)
        if h.exchange in EXCHANGES and _users_row(h)
    ]
    gtts = [
        g
        for g in SandboxGTT.query.filter_by(gtt_status="active", **live)
        if g.exchange in EXCHANGES and _users_row(g) and any(leg.product == "CNC" for leg in g.legs)
    ]
    if not holdings and not gtts:
        return {}

    today = datetime.now(IST).date()
    unmarked = [h for h in holdings if h.split_adjusted_through is None]
    if unmarked:  # made before the column: what it already counts is unknowable, so start today
        for h in unmarked:
            h.split_adjusted_through = today
        db_session.commit()

    marks = [h.split_adjusted_through for h in holdings] + [g.created_at.date() for g in gtts]
    names = sorted({r.symbol for r in [*holdings, *gtts]})
    try:
        actions, covered = _actions(names, min(marks), today)
    except Exception as e:
        logger.exception(f"Could not read splits and bonuses for {names}: {e}")
        why = "splits and bonuses could not be checked"
        return {(h.symbol, h.exchange): f"{h.symbol}: {why}" for h in holdings}

    for gtt in gtts:
        if any(
            a["symbol"] == gtt.symbol and a["date"] > gtt.created_at.date().isoformat()
            for a in actions
        ):
            _cancel_gtt(user_id, gtt)

    unadjusted = {}
    for holding in holdings:
        through = _settled_through(holding, today)
        for action in actions:
            day = datetime.fromisoformat(action["date"]).date()
            if (
                action["symbol"] != holding.symbol
                or not holding.split_adjusted_through < day <= through
            ):
                continue
            if action["ratio"] is None:
                unadjusted[(holding.symbol, holding.exchange)] = (
                    f"{holding.symbol}: the share count changed on {day} (split, bonus or "
                    "consolidation) by an unknown ratio. Its quantity and average are left as they were."
                )
                break
            if not _apply(holding, day, Decimal(str(action["ratio"]))):
                break
        else:
            if covered:
                quiet = min(covered - timedelta(days=LATE_DATA_DAYS), through)
                if quiet > holding.split_adjusted_through:
                    holding.split_adjusted_through = quiet
                    db_session.commit()
    return unadjusted


def _users_row(row) -> bool:
    from sandbox.replay_pass import is_explicit

    return not is_explicit(row.replay_run_id)


def _settled_through(holding, today):
    """The last ex-date this holding may take now: shares bought or sold before it that still wait
    for T+1 are counted the old way, so they settle first."""
    waiting = [
        p.created_at.date()
        for p in SandboxPositions.query.filter_by(
            user_id=holding.user_id, symbol=holding.symbol, exchange=holding.exchange, product="CNC"
        ).filter(SandboxPositions.quantity != 0)
        if _users_row(p)
    ]
    return min([today, *waiting])


def _apply(holding, day, ratio) -> bool:
    """One ratio, once. False when the row changed under us: the next call takes it up."""
    from sandbox.fund_manager import FundManager

    exact = holding.quantity * ratio
    quantity = math.floor(exact + Decimal("0.000001"))  # 3 x 4/3 is 4, not 3.999...
    average = (holding.average_price / ratio).quantize(Decimal("0.000001"))
    values = {"quantity": quantity, "average_price": average, "split_adjusted_through": day}
    if holding.ltp:
        values["ltp"] = (holding.ltp / ratio).quantize(Decimal("0.01"))
        values["pnl"] = ((values["ltp"] - average) * quantity).quantize(Decimal("0.01"))
    won = db_session.execute(
        update(SandboxHoldings)
        .where(
            SandboxHoldings.id == holding.id,
            SandboxHoldings.quantity == holding.quantity,
            SandboxHoldings.split_adjusted_through == holding.split_adjusted_through,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if won.rowcount != 1:
        db_session.rollback()
        return False
    # A fraction of a share is paid in cash, here at its cost, so it books no profit or loss.
    cash = (max(exact - quantity, Decimal(0)) * average).quantize(Decimal("0.01"))
    if cash > 0:
        ok, message = FundManager(holding.user_id).stage_credit_sale_proceeds(
            cash, f"Fraction of {holding.symbol} on {day}"
        )
        if not ok:
            db_session.rollback()
            logger.error(f"{holding.symbol}: split of {day} not applied: {message}")
            return False
    db_session.commit()
    db_session.refresh(holding)
    logger.info(f"{holding.symbol}: {ratio} for 1 on {day}, now {quantity} at {average}")
    return True


def _cancel_gtt(user_id, gtt):
    from sandbox.gtt_manager import GTTManager

    gtt_id, name = gtt.gtt_id, gtt.symbol
    ok, response, _status = GTTManager(user_id).cancel_gtt(gtt_id)
    if ok:
        logger.warning(
            f"Cancelled GTT {gtt_id}: {name} split or issued a bonus after it was placed"
        )
    else:
        logger.error(f"Could not cancel GTT {gtt_id} on {name}: {response.get('message')}")
