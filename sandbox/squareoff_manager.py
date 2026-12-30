# sandbox/squareoff_manager.py
"""
Square-Off Manager - Handles automatic position closure at exchange-specific times

Features:
- Auto square-off for MIS positions at configured times
- Exchange-specific timings (NSE/BSE: 3:15 PM, CDS/BCD: 4:45 PM, MCX: 11:30 PM, NCDEX: 5:00 PM)
- Market order creation for position closure
- Background scheduler for automatic execution
- Configurable square-off times
"""

import os
import sys
import threading
from datetime import datetime, time, timedelta
from decimal import Decimal
from time import monotonic

# Add parent directory to path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from broker.stock_simulator.api.expiry_reference import expiry_reference_now
from database.market_calendar_db import get_effective_session_window
from database.sandbox_db import SandboxPositions, db_session, get_config
from sandbox.book_day import booking_at, last_fill_at
from sandbox.position_manager import PositionManager, resting_market_orders
from sandbox.replay_pass import of_this_pass
from sandbox.session_boundary import IST, LAPSED_REASON, day_order_lapsed
from utils.logging import get_logger
from utils.runtime import gthread_active
from utils.square_off import SquareOff, hedge_held_message

logger = get_logger(__name__)

#: Longest a sweep waits for one already running before it gives up, under the
#: gthread worker only. The backup job runs every minute, so a sweep skipped
#: here is retried within one.
SWEEP_WAIT_SECONDS = 120.0

#: How long before the close a session too short or late for the configured time is squared off (Trade).
SHORT_SESSION_LEAD = timedelta(minutes=15)

#: How often the sweep tries again to price a square-off it missed (Trade).
CATCH_UP_EVERY_SECONDS = 60

#: One square-off sweep at a time in this process. The exchange's own job and
#: the one-minute backup both fire at the square-off minute on two scheduler
#: threads (max_instances is per job, not per function), and two sweeps side
#: by side each loaded the same MIS positions and each sent a closing order.
#: Taken only by scheduler threads, which are green under eventlet, so a
#: plain lock is the right kind.
_sweep_lock = threading.Lock()


def _resting_exits(position) -> list:
    """The resting market orders that will close (part of) this position."""
    action = "SELL" if position.quantity > 0 else "BUY"
    orders = resting_market_orders(position.user_id, position.symbol, position.exchange, position.product)
    return [o for o in orders if o.action == action]


def _carried(position, now) -> bool:
    """Fork (Trade): a replay's MIS row last filled on an earlier day missed that day's square-off.
    ``_last_checked`` says so only to the process that saw that day; the last fill says it after a restart."""
    last = last_fill_at(position)
    return last is not None and last.date() < now.date()


def _exit_waiting(position) -> bool:
    """Do resting market orders already cover this position's close?"""
    return sum(o.pending_quantity for o in _resting_exits(position)) >= abs(position.quantity)


class SquareOffManager:
    """Manages automatic square-off of MIS positions"""

    def __init__(self):

        # Load square-off times from config
        self.square_off_times = {
            "NSE": self._parse_time(get_config("nse_bse_square_off_time", "15:15")),
            "BSE": self._parse_time(get_config("nse_bse_square_off_time", "15:15")),
            "NFO": self._parse_time(get_config("nse_bse_square_off_time", "15:15")),
            "BFO": self._parse_time(get_config("nse_bse_square_off_time", "15:15")),
            "CDS": self._parse_time(get_config("cds_bcd_square_off_time", "16:45")),
            "BCD": self._parse_time(get_config("cds_bcd_square_off_time", "16:45")),
            "MCX": self._parse_time(get_config("mcx_square_off_time", "23:30")),
            "NCDEX": self._parse_time(get_config("ncdex_square_off_time", "17:00")),
        }
        # The broker clock at the last completed check, per pass: a replay can cross a whole square-off
        # window between two, and its clock says nothing about live time or another pass.
        self._last_checked = {}
        self._run_id = None  # the pass running at the current check
        # Per pass too: ids of positions whose close failed, due again at that pass's next check
        self._overdue = {}
        # Longs kept as hedges (D743): told to the trader once a day each, not at every 5 s check
        self._told_held = set()
        self._newly_held = []
        self._caught_up_at = None  # monotonic time of the last missed square-off look
        self._replay_clock: datetime | None = None  # set by the sweep while a replay runs

    def cutoff(self, exchange, day) -> time | None:
        """The square-off time of ``exchange`` on ``day``: the configured one, unless ``day`` has a
        special session it is not inside (short or evening), then shortly before that close (Trade).
        None: no square-off on this exchange."""
        configured = self.square_off_times.get(exchange)
        if not configured:
            return None
        window = get_effective_session_window(day, exchange)
        if not window or not window.get("is_special"):
            return configured
        start, end = (datetime.fromtimestamp(window[k] / 1000, IST) for k in ("start_ms", "end_ms"))
        if start.date() == day == end.date() and not start.time() < configured < end.time():
            return (end - SHORT_SESSION_LEAD).time()
        return configured

    def resting_past_cutoff(self, order, now: datetime) -> bool:
        """Was this MIS order already resting when the square-off time of ``now``'s day passed?"""
        cut = self.cutoff(order.exchange, now.astimezone(IST).date())
        if not cut:
            return False
        due = datetime.combine(now.astimezone(IST).date(), cut)
        return order.broker_timestamp < due <= now.astimezone(IST).replace(tzinfo=None)

    def _replay_cutoff_close(self, position, now: datetime) -> tuple[datetime | None, dict | None]:
        """The instant and book of this position's square-off under a replay: the cut-off of the day it was
        last filled, at the price the tape opened that minute with, however late the sweep looks. (None, None)
        when that is still ahead, or the tape has no print there."""
        from sandbox import replay_range

        last = last_fill_at(position)
        cut = last and self.cutoff(position.exchange, last.date())
        if not cut:
            return None, None
        due = datetime.combine(last.date(), cut)
        if not last < due <= now.astimezone(IST).replace(tzinfo=None):
            return None, None
        due = IST.localize(due)
        for bar in replay_range._bars(position.symbol, position.exchange, due.date()):
            if bar["timestamp"] >= due.timestamp():
                if datetime.fromtimestamp(bar["timestamp"], IST).date() != due.date():
                    break
                bid, ask = replay_range._book(Decimal(str(bar["open"])))
                return due, {"ltp": bar["open"], "bid": bid, "ask": ask}
        return None, None

    def _due(self, exchange, now):
        """Is `exchange`'s MIS due at `now`: past today's square-off time, or an earlier day's passed unchecked."""
        square_off_time = self.cutoff(exchange, now.date())
        if not square_off_time:
            return False
        last = self._last_checked.get(self._run_id)
        return now.time() >= square_off_time or (
            last is not None and last.date() < now.date() and last.time() < self.cutoff(exchange, last.date())
        )

    def _parse_time(self, time_str):
        """Parse time string (HH:MM) to time object"""
        try:
            hour, minute = map(int, time_str.split(":"))
            return time(hour=hour, minute=minute)
        except Exception as e:
            logger.exception(f"Error parsing time '{time_str}': {e}")
            return time(15, 15)  # Default to 3:15 PM

    def check_and_square_off(self):
        """
        Check if it's time to square-off positions and execute
        Should be called frequently (e.g., every minute)

        Sweeps run one after another, never side by side: a sweep that finds
        another running waits for it and then works from what that one left,
        so each due position is closed by exactly one of them.
        """
        # Bounded under gthread only; elsewhere a sweep waits as long as the
        # one before it takes, so it is never skipped where it used to run.
        wait = SWEEP_WAIT_SECONDS if gthread_active() else -1
        if not _sweep_lock.acquire(timeout=wait):
            logger.warning(
                "Square-off sweep skipped: the previous sweep is still running; "
                "the next scheduled check retries"
            )
            return
        try:
            self._check_and_square_off()
        finally:
            _sweep_lock.release()

    def _check_and_square_off(self):
        try:
            from sandbox.replay_pass import end_previous_pass

            # The periodic check: the websocket engine does not poll
            run_id = self._run_id = end_previous_pass()

            # Bars first: a level reached before the close or the square-off fills before they cancel it
            from sandbox import replay_range
            from sandbox.execution_engine import ExecutionEngine

            replay_range.sweep_new_bar(ExecutionEngine())

            # The broker's own "now": the replay clock under stock_simulator, else the wall clock.
            now = expiry_reference_now()

            # Step 1: Cancel MIS orders past square-off time and orders whose day has closed
            cancelled_count = self._cancel_lapsed_orders(now)

            # Step 1b: Cancel open orders on expired F&O contracts. Expired
            # POSITIONS are settled by position_manager, but an unfilled
            # LIMIT/SL order on an expired contract had no reaper: it sat
            # "open" forever, kept its margin blocked, and its symbol -- gone
            # from the master contract after the daily refresh -- made the
            # WebSocket engine log token-lookup errors on every boot.
            cancelled_count += self._cancel_expired_contract_orders()

            # Step 1c: Settle positions on expired F&O contracts. Runs the
            # same cleanup the boot catch-up uses, so expiry settlement is
            # proactive (every minute via the backup job) instead of waiting
            # for someone to open the positionbook. Cheap when nothing has
            # expired: one query, no matches, return. Timing (expiry-day
            # close vs next day) and option settlement price are governed by
            # the expiry_settlement_timing / option_expiry_settlement configs.
            try:
                from sandbox.position_manager import cleanup_expired_contracts

                cleanup_expired_contracts()
            except Exception as e:
                logger.exception(f"Error settling expired positions: {e}")

            # An earlier session's square-off that nothing has done (restarted, and no login ran the
            # catch-up): the same catch-up, once its price can be read (Trade)
            if self._caught_up_at is None or monotonic() - self._caught_up_at >= CATCH_UP_EVERY_SECONDS:
                self._caught_up_at = monotonic()
                from sandbox.catch_up_processor import catch_up_mis_squareoff

                catch_up_mis_squareoff(only_priced=True)

            # Step 2: Get all open MIS positions (quantity != 0)
            mis_positions = (
                SandboxPositions.query.filter_by(product="MIS")
                .filter(SandboxPositions.quantity != 0)
                .all()
            )

            positions_to_close = []
            if mis_positions:
                mis_positions.sort(key=lambda p: p.id)  # never the database's row order
                # Check each position against its exchange's square-off time
                for position in mis_positions:
                    exchange = position.exchange

                    if not self.square_off_times.get(exchange):
                        logger.warning(f"No square-off time configured for exchange {exchange}")
                        continue

                    if not of_this_pass(position, run_id):
                        continue  # not this replay's: its clock does not square it off
                    if _exit_waiting(position):
                        continue  # already sent; it rests until a usable quote or the session's close
                    if (
                        position.id in self._overdue.get(run_id, ())
                        or self._due(exchange, now)
                        or (run_id is not None and _carried(position, now))
                    ):
                        positions_to_close.append(position)
            else:
                logger.debug("No MIS positions to square-off")

            failed = None
            self._newly_held = []
            if positions_to_close:
                logger.info(f"Found {len(positions_to_close)} MIS positions to square-off")
                self._replay_clock = None if run_id is None else now
                failed = self._square_off_positions(positions_to_close)
                self._replay_clock = None  # a forced square-off closes as of now
            else:
                logger.debug(f"No positions due for square-off at {now.strftime('%H:%M')}")
            self._overdue[run_id] = failed or set()
            # Sent but not filled (no usable quote): the trader is told, once, as the exit is not resent
            unfilled = [p.symbol for p in positions_to_close if p.quantity and _exit_waiting(p)]
            # always: a stuck close must not leave later days' new positions "missed"
            self._last_checked[run_id] = now

            # Notify UI if anything changed. The per-position close goes through
            # _execute_order (already publishes SandboxOrderFilledEvent), so
            # Positions/OrderBook will refresh per-fill. But the auto-cancel
            # path bypasses the service layer entirely, so without this emit
            # OrderBook would miss the cancellations until manual refresh.
            closed = len(positions_to_close) - len(failed or ())
            if cancelled_count or closed or unfilled or self._newly_held:
                try:
                    from events import SandboxAutoSquareOffEvent
                    from utils.event_bus import bus

                    bus.publish(
                        SandboxAutoSquareOffEvent(
                            mode="analyze",
                            api_type="sandbox.auto_squareoff",
                            cancelled_orders=cancelled_count,
                            closed_positions=closed,
                            unfilled=unfilled,
                            held=self._newly_held,
                        )
                    )
                except Exception as pub_err:
                    logger.debug(f"Failed to publish SandboxAutoSquareOffEvent: {pub_err}")

        except Exception as e:
            logger.exception(f"Error checking square-off conditions: {e}")

    def _cancel_expired_contract_orders(self):
        """Cancel open orders whose F&O contract has expired.

        Mirrors _check_and_close_expired_positions (which settles expired
        positions) for the order book. Cancelling via OrderManager.cancel_order
        releases the blocked margin, exactly like the MIS auto-cancel above.
        Equity orders (no parseable expiry) are never touched.

        Returns the number of orders cancelled.
        """
        cancelled_count = 0
        try:
            from database.sandbox_db import SandboxOrders
            from sandbox.order_manager import OrderManager
            from sandbox.position_manager import (
                get_contract_expiry,
                is_contract_expired_now,
            )

            open_orders = SandboxOrders.query.filter(
                SandboxOrders.order_status.in_(["open", "trigger pending"])
            ).all()

            for order in open_orders:
                expiry_date = get_contract_expiry(order.symbol, order.exchange)
                # Same timing rule as position settlement: with the default
                # expiry_day_close config an order dies at the closing bell of
                # expiry day, not the following midnight.
                if not is_contract_expired_now(
                    order.symbol, order.exchange, expiry_date
                ) or not of_this_pass(order, self._run_id):
                    continue

                try:
                    order_manager = OrderManager(order.user_id)
                    success, response, status_code = order_manager.cancel_order(
                        order.orderid, "Cancelled: the contract expired"
                    )
                    if success:
                        logger.info(
                            f"Auto-cancelled order {order.orderid} for {order.symbol}: "
                            f"contract expired {expiry_date}"
                        )
                        cancelled_count += 1
                    else:
                        logger.error(
                            f"Failed to cancel expired-contract order {order.orderid}: "
                            f"{response.get('message', 'Unknown error')}"
                        )
                except Exception as e:
                    logger.exception(
                        f"Error cancelling expired-contract order {order.orderid}: {e}"
                    )

            from database.sandbox_db import SandboxGTT
            from sandbox.gtt_manager import GTTManager

            for gtt in SandboxGTT.query.filter(SandboxGTT.gtt_status == "active").all():
                expiry_date = get_contract_expiry(gtt.symbol, gtt.exchange)
                if is_contract_expired_now(gtt.symbol, gtt.exchange, expiry_date) and of_this_pass(gtt, self._run_id):
                    success, response, _ = GTTManager(gtt.user_id).cancel_gtt(gtt.gtt_id)
                    if success:
                        cancelled_count += 1
                    else:
                        logger.error(f"Failed to cancel expired-contract GTT {gtt.gtt_id}: {response.get('message')}")

            if cancelled_count > 0:
                logger.info(f"Auto-cancelled {cancelled_count} open orders on expired contracts")
        except Exception as e:
            logger.exception(f"Error in _cancel_expired_contract_orders: {e}")

        return cancelled_count

    def _cancel_lapsed_orders(self, now):
        """Cancel open orders that are over: MIS past its exchange's square-off time, and any
        product once its day's session has closed (day_order_lapsed).

        Returns the number of orders successfully cancelled, so the caller
        can decide whether to emit a UI-refresh event.
        """
        cancelled_count = 0
        try:
            from database.sandbox_db import SandboxOrders
            from sandbox.order_manager import OrderManager

            # "open" and "trigger pending" (SL/SL-M still resting in the Stop-Loss book)
            open_orders = SandboxOrders.query.filter(
                SandboxOrders.order_status.in_(["open", "trigger pending"])
            ).all()

            if not open_orders:
                return 0

            for order in open_orders:
                exchange = order.exchange

                # The square-off's own resting exit is not "over" at the square-off time: cancelling it
                # sent a new one every sweep for as long as the contract had no usable quote.
                due = (
                    order.product == "MIS"
                    and order.strategy != "AUTO_SQUARE_OFF"
                    and self._due(exchange, now)
                )
                if of_this_pass(order, self._run_id) and (due or day_order_lapsed(order, now)):
                    reason = "Cancelled at the MIS square-off time" if due else LAPSED_REASON
                    try:
                        order_manager = OrderManager(order.user_id)
                        success, response, status_code = order_manager.cancel_order(
                            order.orderid, reason
                        )

                        if success:
                            logger.info(
                                f"Auto-cancelled {order.product} order {order.orderid} for {order.symbol}: its session is over"
                            )
                            cancelled_count += 1
                        else:
                            logger.error(
                                f"Failed to cancel lapsed order {order.orderid}: {response.get('message', 'Unknown error')}"
                            )

                    except Exception as e:
                        logger.exception(f"Error cancelling lapsed order {order.orderid}: {e}")

            if cancelled_count > 0:
                logger.info(
                    f"Auto-cancelled {cancelled_count} open orders whose session is over"
                )

        except Exception as e:
            logger.exception(f"Error in _cancel_lapsed_orders: {e}")

        return cancelled_count

    def _square_off_positions(self, positions):
        """Square-off a list of positions; returns the ids of the ones that failed.

        Under a replay (``_replay_clock``) each is closed as of its cut-off, not as of this look."""
        success_count = 0
        failed = set()

        # Buy-backs first (Trade D714), and no hedge is sold over a short still open (D743): the long is
        # due again at the next check, once the buy-back shows filled.
        for position in SquareOff(positions, lambda p: p.quantity, lambda p: p.exchange):
            try:
                pm = PositionManager(position.user_id)
                if pm.short_covered_by(position.symbol, position.exchange, position.product):
                    key = (position.id, expiry_reference_now().date())
                    if key not in self._told_held:
                        self._told_held.add(key)
                        self._newly_held.append(position.symbol)
                        logger.warning(f"Auto square-off: {hedge_held_message(position.symbol)}")
                    failed.add(position.id)
                    continue
                at, quote = (
                    (None, None)
                    if self._replay_clock is None
                    else self._replay_cutoff_close(position, self._replay_clock)
                )
                with booking_at(at):
                    success, response, status_code = pm.close_position(
                        position.symbol, position.exchange, position.product,
                        **({"quote": quote} if quote else {}),
                    )

                if success:
                    logger.info(
                        f"Auto square-off: {position.symbol} for user {position.user_id} - "
                        f"OrderID: {response.get('orderid', 'N/A')}"
                    )
                    success_count += 1
                else:
                    logger.error(
                        f"Failed to square-off {position.symbol} for user {position.user_id}: "
                        f"{response.get('message', 'Unknown error')}"
                    )
                    failed.add(position.id)

            except Exception as e:
                logger.exception(f"Error squaring-off position {position.symbol}: {e}")
                failed.add(position.id)

        logger.info(f"Square-off completed: {success_count} successful, {len(failed)} failed")
        return failed

    def force_square_off_all_mis(self):
        """Force square-off all MIS positions immediately"""
        # Same one-at-a-time rule as the scheduled sweep it would otherwise race.
        with _sweep_lock:
            return self._force_square_off_all_mis()

    def _force_square_off_all_mis(self):
        try:
            mis_positions = (
                SandboxPositions.query.filter_by(product="MIS")
                .filter(SandboxPositions.quantity != 0)
                .all()
            )

            if not mis_positions:
                logger.info("No MIS positions to force square-off")
                return True, "No positions to square-off"

            logger.warning(f"Force squaring-off {len(mis_positions)} MIS positions")
            self._square_off_positions(mis_positions)

            return True, f"Force square-off initiated for {len(mis_positions)} positions"

        except Exception as e:
            logger.exception(f"Error force squaring-off positions: {e}")
            return False, f"Error: {str(e)}"

    def get_time_to_square_off(self, exchange):
        """Get time remaining until square-off for an exchange"""
        try:
            square_off_time = self.square_off_times.get(exchange)

            if not square_off_time:
                return None

            now = expiry_reference_now()
            current_time = now.time()

            # Create datetime objects for comparison
            square_off_dt = datetime.combine(now.date(), square_off_time)
            current_dt = datetime.combine(now.date(), current_time)

            # Calculate time difference
            time_diff = square_off_dt - current_dt

            # If time has passed, return 0 or negative
            return time_diff.total_seconds()

        except Exception as e:
            logger.exception(f"Error calculating time to square-off: {e}")
            return None

    def get_square_off_status(self):
        """Get status of square-off times for all exchanges"""
        try:
            now = expiry_reference_now()
            current_time = now.time()

            status = {}

            for exchange, square_off_time in self.square_off_times.items():
                time_to_square_off = self.get_time_to_square_off(exchange)

                status[exchange] = {
                    "square_off_time": square_off_time.strftime("%H:%M"),
                    "current_time": current_time.strftime("%H:%M"),
                    "time_remaining_seconds": int(time_to_square_off) if time_to_square_off else 0,
                    "is_past_square_off": current_time >= square_off_time,
                }

            return status

        except Exception as e:
            logger.exception(f"Error getting square-off status: {e}")
            return {}


def run_square_off_check():
    """Run one cycle of square-off check"""
    som = SquareOffManager()
    som.check_and_square_off()


if __name__ == "__main__":
    """Run square-off manager in standalone mode"""
    import time as time_module

    logger.info("Starting Sandbox Square-Off Manager")

    from database.sandbox_db import init_db

    init_db()

    som = SquareOffManager()

    # Display square-off times
    status = som.get_square_off_status()
    logger.info("Configured square-off times:")
    for exchange, info in status.items():
        logger.info(f"  {exchange}: {info['square_off_time']} IST")

    # Run check every minute
    check_interval = 60  # 1 minute

    try:
        while True:
            run_square_off_check()
            time_module.sleep(check_interval)
    except KeyboardInterrupt:
        logger.info("Square-off manager stopped by user")
    except Exception as e:
        logger.exception(f"Square-off manager error: {e}")
