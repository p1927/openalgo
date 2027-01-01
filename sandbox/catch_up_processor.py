# sandbox/catch_up_processor.py
"""
Catch-Up Processor - Handles missed scheduled jobs after app restart

Features:
- T+1 settlement catch-up for CNC positions
- Daily PnL reset catch-up if app was down during SESSION_EXPIRY_TIME
- Called after master contract download completes (fresh login)
"""

import os
import threading
from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal

import pytz

from utils.logging import get_logger

logger = get_logger(__name__)

# IST timezone
IST = pytz.timezone("Asia/Kolkata")

#: Single-flight guard for run_catch_up_tasks. Only ever acquired without
#: blocking, so nothing waits on it, from a green thread or a real one.
_catch_up_lock = threading.Lock()


def _missed_square_off(position, squareoff_manager):
    """When the missed square-off was due (naive IST) and the last 1m close before it.

    The session is that of the position's last fill. The price is None when it cannot be read: an
    explicit or fallback replay's row (history answers another pass's tape), a replay running that
    has not reached that square-off, or no candle served.
    """
    from database.auth_db import ApiKeys, decrypt_token
    from database.sandbox_db import SandboxTrades
    from sandbox.replay_range import replay_now
    from services.history_service import get_history

    contract = {
        "user_id": position.user_id,
        "symbol": position.symbol,
        "exchange": position.exchange,
        "product": position.product,
    }
    last_fill = (
        SandboxTrades.query.filter_by(**contract)
        .order_by(SandboxTrades.trade_timestamp.desc())
        .first()
    )
    if last_fill:
        day = last_fill.trade_timestamp.date()  # stored as IST wall time
    else:
        day = pytz.utc.localize(position.updated_at).astimezone(IST).date()  # database clock
    due = datetime.combine(day, squareoff_manager.cutoff(position.exchange, day))

    if position.replay_run_id is not None:
        return due, None
    try:
        due_epoch = IST.localize(due).timestamp()
        now = replay_now()
        if now is not None and now < due_epoch:
            return due, None  # history is cut at, or moved to, the replay's clock
        key = ApiKeys.query.first()
        if key is None:
            return due, None
        ok, response, _status = get_history(
            position.symbol,
            position.exchange,
            "1m",
            day.isoformat(),
            day.isoformat(),
            api_key=decrypt_token(key.api_key_encrypted),
            background=True,
        )
        if not ok:
            logger.warning(f"Catch-up: no history for {position.symbol}: {response.get('message')}")
            return due, None
        before = [b for b in response["data"] if b["timestamp"] < due_epoch and b["close"] > 0]
        if not before:
            return due, None
        return due, Decimal(str(max(before, key=lambda b: b["timestamp"])["close"]))
    except Exception:  # the square-off must still happen
        logger.exception(f"Catch-up: could not read the square-off price of {position.symbol}")
        return due, None


def _was_a_held_hedge(position, due) -> bool:
    """Fork (Trade D743, D746): whether this long option covered a short that was open at its square-off or
    later. Such a long was kept on purpose, so the price of that square-off is not its price."""
    from database.sandbox_db import SandboxTrades
    from sandbox.position_manager import get_contract_expiry
    from utils.square_off import option_group

    group = option_group(position.symbol, position.exchange)
    if group is None or position.quantity <= 0:
        return False
    trades = SandboxTrades.query.filter_by(user_id=position.user_id, exchange=position.exchange)
    net = Counter()
    for trade in trades.order_by(SandboxTrades.trade_timestamp, SandboxTrades.id):
        if option_group(trade.symbol, trade.exchange) != group:
            continue
        # A short of an earlier expiry settled, with or without a trade, before the square-off.
        if get_contract_expiry(trade.symbol, trade.exchange) < due.date():
            continue
        if trade.trade_timestamp > due and any(q < 0 for q in net.values()):
            return True
        net[trade.symbol, trade.product] += trade.quantity if trade.action == "BUY" else -trade.quantity
    return any(q < 0 for q in net.values())


def _stage_square_off_fill(position, quantity, price, when):
    """The order, trade and charges of a catch-up close, committed by the caller with the position."""
    from sqlalchemy import null

    from database.sandbox_db import SandboxOrders, SandboxTrades, db_session
    from sandbox.execution_engine import ExecutionEngine
    from sandbox.fund_manager import FundManager
    from sandbox.order_manager import OrderManager

    fill = {
        "user_id": position.user_id,
        "symbol": position.symbol,
        "exchange": position.exchange,
        "product": position.product,
        "action": "SELL" if quantity > 0 else "BUY",
        "quantity": abs(quantity),
        "strategy": "AUTO_SQUARE_OFF",
    }
    orderid = OrderManager(position.user_id)._generate_order_id()
    order = SandboxOrders(
        orderid=orderid,
        price_type="MARKET",
        price=price,
        order_status="complete",
        average_price=price,
        filled_quantity=abs(quantity),
        pending_quantity=0,
        margin_blocked=null(),
        replay_run_id=position.replay_run_id,
        order_timestamp=when,
        update_timestamp=when,
        broker_timestamp=when,
        **fill,
    )
    db_session.add(order)
    charges = ExecutionEngine._charges_for_fill(order, price)
    db_session.add(
        SandboxTrades(
            tradeid=ExecutionEngine()._generate_trade_id(),
            orderid=orderid,
            price=price,
            trade_timestamp=when,
            broker_timestamp=when,
            **fill,
            **charges.as_columns(),
        )
    )
    if charges.total > 0:
        ok, reason = FundManager(position.user_id).stage_charges(
            charges.total, f"Catch-up MIS square-off: {position.symbol}"
        )
        if not ok:
            raise RuntimeError(f"charges not debited: {reason}")


def _cancel_resting_closes(position, action, keep=()):
    """A close still waiting for the exchange to open would open the opposite position now.

    `keep` names the exits the catch-up left the rest of the position to.
    """
    from database.sandbox_db import SandboxOrders
    from sandbox.order_manager import OrderManager

    resting = SandboxOrders.query.filter(
        SandboxOrders.user_id == position.user_id,
        SandboxOrders.symbol == position.symbol,
        SandboxOrders.exchange == position.exchange,
        SandboxOrders.product == "MIS",
        SandboxOrders.action == action,
        SandboxOrders.order_status.in_(("open", "trigger pending")),
    ).all()
    for order in resting:
        if order.orderid not in keep:
            OrderManager(position.user_id).cancel_order(
                order.orderid, "Cancelled by the MIS square-off of its position"
            )


def catch_up_mis_squareoff(only_priced=False):
    """
    Check and square-off any MIS positions from previous days.

    ``only_priced`` (the square-off sweep, Trade): leave a position whose square-off price cannot be
    read yet, for a later look or the login catch-up, instead of closing it at the last price seen.
    MIS positions are intraday and should NEVER carry overnight
    Called after master contract download completes

    The close's P&L and charges are booked to the day the square-off was due (book_day.booking_at),
    never to today's figures.
    """
    try:
        from database.sandbox_db import SandboxPositions, db_session
        from sandbox.book_day import booking_at, live_session_day, session_day
        from sandbox.fund_manager import FundManager
        from sandbox.position_manager import (
            PositionManager,
            claim_position_for_settlement,
            get_contract_expiry,
            is_contract_expired_now,
            tell_strategy_book,
        )
        from sandbox.replay_pass import is_explicit
        from sandbox.session_boundary import last_session_expiry_utc

        session_expiry_str = os.getenv("SESSION_EXPIRY_TIME", "03:00")
        last_session_expiry = last_session_expiry_utc(session_expiry_str, datetime.now(IST))

        # Crypto / 24x7 brokers have no daily session boundary, so there is no
        # scheduled square-off to catch up. Mirroring squareoff_manager, skip any
        # exchange that has no configured square-off time.
        from utils.session import is_session_expiry_disabled

        if is_session_expiry_disabled():
            logger.debug(
                "Catch-up: skipping MIS square-off because session expiry is disabled (crypto/24x7)"
            )
            return

        from sandbox.squareoff_manager import SquareOffManager, _resting_exits
        from utils.square_off import SquareOff, hedge_held_message

        squareoff_manager = SquareOffManager()
        configured_exchanges = set(squareoff_manager.square_off_times)

        # Square off MIS positions that were not touched since the last session
        # boundary. Use updated_at (database UTC clock), not created_at: reopened
        # symbols reuse the same row and keep an old created_at (#1794).
        stale_mis_positions = (
            SandboxPositions.query.filter_by(product="MIS")
            .filter(
                SandboxPositions.quantity != 0,
                SandboxPositions.updated_at < last_session_expiry,
            )
            .all()
        )
        # Fork (Trade): an explicit replay's row is squared off by its own clock (squareoff_manager) and
        # ended with its pass; the machine's day says nothing about it.
        stale_mis_positions = [p for p in stale_mis_positions if not is_explicit(p.replay_run_id)]

        if not stale_mis_positions:
            logger.debug("Catch-up: No stale MIS positions found")
            return

        logger.info(
            f"Catch-up: Found {len(stale_mis_positions)} stale MIS positions from previous days"
        )

        # Process each stale MIS position manually (not through normal close flow)
        # This ensures we don't add to today_realized_pnl
        for position in SquareOff(stale_mis_positions, lambda p: p.quantity, lambda p: p.exchange):
            if position.exchange not in configured_exchanges:
                logger.debug(
                    f"Catch-up: skipping {position.symbol} on {position.exchange} "
                    "(no square-off time configured)"
                )
                continue
            # What a resting exit covers is left to it (D701): closing that here too would let it open
            # a new position the other way.
            exits = _resting_exits(position)
            covered = sum(o.pending_quantity for o in exits)
            if covered >= abs(position.quantity):
                continue
            # Nor is a hedge sold while the short it covers waits for that exit (D743).
            if PositionManager(position.user_id).short_covered_by(
                position.symbol, position.exchange, position.product
            ):
                logger.warning(f"Catch-up: {hedge_held_message(position.symbol)}")
                continue

            try:
                # Read before the claim: no broker call while the write lock is held.
                when, missed_price = _missed_square_off(position, squareoff_manager)
                expired = is_contract_expired_now(
                    position.symbol, position.exchange, get_contract_expiry(position.symbol, position.exchange)
                )
                if not expired and _was_a_held_hedge(position, when):
                    # Released only now: sold as an order at today's price (D853)
                    ok, response, _code = PositionManager(position.user_id).close_position(
                        position.symbol, position.exchange, position.product
                    )
                    if not ok:
                        logger.error(f"Catch-up: {position.symbol} not closed: {response.get('message')}")
                    continue
                if only_priced and not missed_price:
                    continue

                # Claim the row first: a second catch-up (another device's
                # login) or a fill may be acting on it too. The boundary test
                # is repeated under the claim, so a position traded since the
                # query is no longer treated as left over from a past session.
                if not claim_position_for_settlement(
                    position,
                    position.quantity,
                    SandboxPositions.updated_at < last_session_expiry,
                ):
                    db_session.rollback()
                    logger.info(
                        f"Catch-up: {position.symbol} was settled or changed elsewhere; skipping"
                    )
                    continue

                user_id = position.user_id
                symbol = position.symbol
                sign = 1 if position.quantity > 0 else -1
                held = sign * covered  # stays open, for the resting exit to close
                quantity = position.quantity - held  # what this catch-up closes
                avg_price = Decimal(str(position.average_price))
                blocked = Decimal(str(position.margin_blocked or 0))
                margin_blocked = (blocked * abs(quantity) / abs(position.quantity)).quantize(
                    Decimal("0.01")
                )

                if missed_price:
                    settlement_price = missed_price
                else:  # MIS may not carry over: close at the last price the sandbox saw
                    settlement_price = (
                        Decimal(str(position.ltp))
                        if position.ltp and Decimal(str(position.ltp)) > 0
                        else avg_price
                    )
                    logger.warning(
                        f"Catch-up: no square-off price for {symbol} on {when:%Y-%m-%d}; "
                        f"closing at the last known {settlement_price}"
                    )

                # Calculate realized P&L (apply contract_value for crypto, e.g. 0.01 for ETHUSD.P)
                from database.token_db import get_symbol_info as _get_sym_info

                _sym_cv = _get_sym_info(symbol, position.exchange)
                _cv = (
                    Decimal(str(_sym_cv.contract_value))
                    if _sym_cv and _sym_cv.contract_value
                    else Decimal("1.0")
                )
                if quantity > 0:
                    realized_pnl = (settlement_price - avg_price) * Decimal(str(quantity)) * _cv
                else:
                    realized_pnl = (
                        (avg_price - settlement_price) * Decimal(str(abs(quantity))) * _cv
                    )

                logger.info(
                    f"Catch-up settling stale MIS: {symbol} for {user_id}, "
                    f"qty={quantity}, pnl={realized_pnl}, margin={margin_blocked}"
                )

                # Booked to the day it was due, as a holding sale is to the day sold (D794): in that
                # day's history, not today's figures. Staged through the one release and charge
                # writers, and committed with the position below.
                with booking_at(when if session_day(when) != live_session_day() else None):
                    FundManager(user_id).stage_release_margin(
                        margin_blocked,
                        realized_pnl,
                        f"Catch-up MIS square-off: {symbol}",
                    )
                    _stage_square_off_fill(position, quantity, settlement_price, when)

                # Update position to closed state
                position.ltp = settlement_price
                position.quantity = held
                position.margin_blocked = blocked - margin_blocked
                # A flat row shows what it realized; an open one, what is still unrealized.
                position.pnl = (
                    (settlement_price - avg_price) * held * _cv if held else realized_pnl
                )
                position.accumulated_realized_pnl = (
                    position.accumulated_realized_pnl or Decimal("0.00")
                ) + realized_pnl
                # DO NOT update today_realized_pnl since this is from a previous day
                position.today_realized_pnl = Decimal("0.00")
                FundManager(user_id).stage_unrealized_pnl()  # or funds count it realized and unrealized

                db_session.commit()
                tell_strategy_book(position, quantity, settlement_price, held)  # no order event says so
                logger.info(f"Catch-up: Settled stale MIS position {symbol} for {user_id}")
                _cancel_resting_closes(
                    position, "SELL" if quantity > 0 else "BUY", {o.orderid for o in exits}
                )

            except Exception as e:
                db_session.rollback()
                logger.exception(f"Error settling stale MIS position {position.symbol}: {e}")

        logger.info("Catch-up: Stale MIS positions settled")

    except Exception as e:
        logger.exception(f"Error in catch-up MIS square-off: {e}")


def catch_up_t1_settlement():
    """
    Check and process T+1 settlement if needed
    Called after master contract download completes
    """
    try:
        from sandbox.holdings_manager import process_all_t1_settlements

        # It picks what is due itself: one cutoff (IST, as positions' created_at is stamped).
        process_all_t1_settlements()

    except Exception as e:
        logger.exception(f"Error in catch-up T+1 settlement: {e}")


def stage_daily_pnl_reset(before=None):
    """Zero the day's figures on funds and positions last changed `before` (None: every row).

    The one reset, for the 03:00 job and its catch-up; the caller commits. A position's updated_at is
    its last fill, which a reset must not move. Returns (funds rows, position rows).
    """
    from sqlalchemy import or_

    from database.sandbox_db import SandboxFunds, SandboxPositions
    from sandbox.replay_pass import FALLBACK

    funds, positions = SandboxFunds.query, SandboxPositions.query
    # Fork (Trade): an explicit replay's row keeps the figure of its replayed day
    positions = positions.filter(
        or_(SandboxPositions.replay_run_id.is_(None), SandboxPositions.replay_run_id == FALLBACK)
    )
    if before is not None:
        funds = funds.filter(SandboxFunds.updated_at < before)
        positions = positions.filter(SandboxPositions.updated_at < before)
    return (
        funds.update({"today_realized_pnl": Decimal("0.00"), "today_charges": Decimal("0.00")}),
        positions.update(
            {"today_realized_pnl": Decimal("0.00"), "updated_at": SandboxPositions.updated_at}
        ),
    )


def catch_up_daily_pnl_reset():
    """
    Check and reset daily PnL if needed
    Called after master contract download completes
    """
    try:
        from sqlalchemy import and_, or_

        from database.sandbox_db import SandboxFunds, SandboxPositions, db_session
        from sandbox.session_boundary import last_session_expiry_utc

        session_expiry_str = os.getenv("SESSION_EXPIRY_TIME", "03:00")
        last_session_expiry = last_session_expiry_utc(session_expiry_str, datetime.now(IST))

        # Check if there are positions with non-zero today_realized_pnl
        # that were last updated before the session boundary
        positions_needing_reset = SandboxPositions.query.filter(
            SandboxPositions.today_realized_pnl.is_not(None),
            SandboxPositions.today_realized_pnl != Decimal("0.00"),
            SandboxPositions.updated_at < last_session_expiry,
        ).count()

        # A funds row is stale when either of its two daily figures is still
        # set: today's realized P&L, or today's charges. A day of buying only
        # (delivery, or a position carried overnight) pays charges and
        # realizes nothing, so testing the P&L alone would leave yesterday's
        # charges showing as today's.
        funds_needing_reset = SandboxFunds.query.filter(
            or_(
                and_(
                    SandboxFunds.today_realized_pnl.is_not(None),
                    SandboxFunds.today_realized_pnl != Decimal("0.00"),
                ),
                and_(
                    SandboxFunds.today_charges.is_not(None),
                    SandboxFunds.today_charges != Decimal("0.00"),
                ),
            ),
            SandboxFunds.updated_at < last_session_expiry,
        ).count()

        if positions_needing_reset > 0 or funds_needing_reset > 0:
            logger.info(
                f"Catch-up: Found {positions_needing_reset} positions, {funds_needing_reset} funds needing PnL reset"
            )

            # Reset all today_realized_pnl that are from before session boundary
            stage_daily_pnl_reset(last_session_expiry)
            db_session.commit()
            logger.info("Catch-up: Daily PnL reset completed")
        else:
            logger.debug("Catch-up: No stale today_realized_pnl found")

    except Exception as e:
        logger.exception(f"Error in catch-up daily PnL reset: {e}")


#: how far back one startup backfills a user's missing snapshots
MAX_SNAPSHOT_BACKFILL_DAYS = 365


def is_pnl_snapshot_day(day) -> bool:
    """Whether a dated P&L snapshot should be written for `day`.

    Indian markets: only trading days, from the market calendar, so a weekend
    or holiday does not clone the previous session's numbers into a new row
    (issue #876). A special session such as Muhurat trading still counts.

    A 24/7 crypto instance (session expiry disabled, as the installer sets for
    a crypto broker) trades every day, weekends included, so every day gets
    its own row. Skipping them would fold Saturday's and Sunday's P&L into
    Monday's.
    """
    from utils.session import is_session_expiry_disabled

    if is_session_expiry_disabled():
        return True

    from database.market_calendar_db import is_market_holiday

    return not is_market_holiday(day)


def catch_up_daily_pnl_snapshot():
    """
    Check and create daily P&L snapshots for missed days
    If the app was down at 23:59 IST, the snapshot wouldn't have been captured
    """
    try:
        from datetime import date, timedelta

        from sqlalchemy import func, or_

        from database.sandbox_db import (
            SandboxDailyPnL,
            SandboxDayFigures,
            SandboxFunds,
            SandboxOrders,
            SandboxTrades,
            db_session,
        )
        from sandbox.book_day import mark_account
        from sandbox.replay_pass import FALLBACK

        yesterday = date.today() - timedelta(days=1)

        # Get all users with funds
        all_funds = SandboxFunds.query.all()

        for funds in all_funds:
            user_id = funds.user_id

            # Every day since the last snapshot, not only yesterday: P&L booked to an
            # earlier day (a T+1 holding sale, a late MIS square-off) lands in that
            # day's figures, and a week of downtime misses a week of snapshots.
            last = (
                db_session.query(func.max(SandboxDailyPnL.date))
                .filter(SandboxDailyPnL.user_id == user_id)
                .scalar()
            )
            day = max(
                last + timedelta(days=1) if last else yesterday,
                yesterday - timedelta(days=MAX_SNAPSHOT_BACKFILL_DAYS),
            )
            while day <= yesterday:
                current, day = day, day + timedelta(days=1)

                # Skip non-trading days (issue #876): without this, an app started on
                # Monday backfills a Sunday snapshot, and one started on Sunday
                # backfills Saturday -- manufacturing the same weekend duplication the
                # 23:59 cron gate now prevents. A 24/7 crypto instance trades every day.
                if not is_pnl_snapshot_day(current):
                    logger.debug(
                        f"Catch-up: Skipping P&L snapshot backfill for {current}: not a trading day"
                    )
                    continue

                if SandboxDailyPnL.query.filter_by(user_id=user_id, date=current).first():
                    continue

                # Each booking is also added to its session day's own row (sandbox/book_day.py);
                # a replayed day's row is not the live book's, so it is no snapshot of it.
                figures = (
                    SandboxDayFigures.query.filter_by(user_id=user_id, day=current, replayed=False)
                    .populate_existing()
                    .first()
                )
                realized = Decimal(str(figures.realized_pnl if figures else 0))

                # For unrealized, we can't know the day's values accurately
                # So we'll set them to 0 (positions may have changed)
                positions_unrealized = Decimal("0.00")
                holdings_unrealized = Decimal("0.00")

                # Charges need no reconstruction: every trade carries what it
                # paid, so the day's are the sum over the day's trades.
                day_start = datetime.combine(current, datetime.min.time())
                charges = Decimal(
                    str(
                        db_session.query(func.coalesce(func.sum(SandboxTrades.total_charges), 0))
                        .outerjoin(SandboxOrders, SandboxOrders.orderid == SandboxTrades.orderid)
                        .filter(
                            # an explicit replay's fills are not the live day's (D749)
                            or_(
                                SandboxOrders.replay_run_id.is_(None),
                                SandboxOrders.replay_run_id == FALLBACK,
                            ),
                            SandboxTrades.user_id == user_id,
                            SandboxTrades.trade_timestamp >= day_start,
                            SandboxTrades.trade_timestamp < day_start + timedelta(days=1),
                        )
                        .scalar()
                        or 0
                    )
                )

                # Only create snapshot if there was some activity. A day of buying
                # only realizes nothing and still paid charges.
                if realized != 0 or funds.realized_pnl or charges != 0:
                    db_session.add(
                        SandboxDailyPnL(
                            user_id=user_id,
                            date=current,
                            realized_pnl=realized,
                            positions_unrealized_pnl=positions_unrealized,
                            holdings_unrealized_pnl=holdings_unrealized,
                            total_mtm=realized,  # Only realized since we don't know unrealized
                            charges=charges,
                            available_balance=funds.available_balance,
                            used_margin=funds.used_margin,
                            portfolio_value=mark_account(funds)[3],
                        )
                    )
                    logger.info(
                        f"Catch-up: Created {current} P&L snapshot for user {user_id}, realized={realized}"
                    )

        db_session.commit()
        logger.info("Catch-up: Daily P&L snapshot backfill completed")

    except Exception as e:
        logger.exception(f"Error in catch-up daily P&L snapshot: {e}")


def run_catch_up_tasks():
    """
    Run all catch-up tasks after master contract download completes
    This ensures scheduled jobs that were missed (due to app being down) are processed

    Note: Runs regardless of sandbox mode - the sandbox database exists independently
    and positions need to be settled even if user is not in analyzer mode

    One run at a time. Every login starts one on its master-contract thread
    (up to five devices at once), and two sweeps settling the same stale
    positions side by side is the race the claims below exist for. A trigger
    that arrives while a run is under way is skipped: the run in progress
    does the same work.
    """
    if not _catch_up_lock.acquire(blocking=False):
        logger.info("Catch-up tasks are already running; skipping this trigger")
        return
    try:
        _run_catch_up_tasks()
    finally:
        _catch_up_lock.release()


def _run_catch_up_tasks():
    try:
        logger.info("Running catch-up tasks after master contract download...")

        # Run MIS square-off catch-up (stale overnight positions)
        catch_up_mis_squareoff()

        # Run T+1 settlement catch-up
        catch_up_t1_settlement()

        # Run daily PnL reset catch-up
        catch_up_daily_pnl_reset()

        # Run daily PnL snapshot catch-up (for missed days)
        catch_up_daily_pnl_snapshot()

        # Fire any GTT whose trigger was crossed while the app was down
        catch_up_gtts()

        logger.info("Catch-up tasks completed")

    except Exception as e:
        logger.exception(f"Error running catch-up tasks: {e}")


def catch_up_gtts():
    """Fire GTTs whose trigger was crossed while the app was down.

    Deliberately not gated by market hours: an off-hours restart is exactly the
    case this exists for, and the polling engine has no market-hours gate
    either, so adding one here would make GTTs behave differently from every
    other resting order.

    The polling engine's own GTT check does it, so a stale price fires nothing
    here either; it also reverts claims stranded by the crash that took the app
    down. Under replay, bars crossed in the meantime fill first.
    """
    try:
        from sandbox import replay_range
        from sandbox.execution_engine import ExecutionEngine

        engine = ExecutionEngine()
        replay_range.sweep_new_bar(engine)
        engine._check_pending_gtts()

    except Exception as e:
        logger.exception(f"Error in GTT catch-up: {e}")
