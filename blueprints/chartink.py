import atexit
import json
import os
import queue
import threading
import time as time_module
import uuid
from collections import defaultdict, deque
from datetime import datetime, time, timedelta
from time import time
from types import SimpleNamespace

import pytz
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from flask import (
    Blueprint,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from database import action_center_db, chartink_db
from database.auth_db import get_api_key_for_tradingview, get_auth_token_broker
from database.chartink_db import (
    ChartinkStrategy,
    ChartinkSymbolMapping,
    add_symbol_mapping,
    bulk_add_symbol_mappings,
    create_strategy,
    db_session,
    delete_strategy,
    delete_symbol_mapping,
    get_all_strategies,
    get_strategy,
    get_strategy_by_webhook_id,
    get_symbol_mappings,
    get_user_strategies,
    toggle_strategy,
    update_strategy_times,
)
from database.settings_db import get_analyze_mode, mode_change_refusal
from database.strategy_book_db import LIVE, SANDBOX, get_strategy_orders, position_contract
from database.symbol import enhanced_search_symbols
from events.agent_events import NeedsYouEvent
from limiter import limiter
from services import webhook_alert_dedupe
from utils import runtime
from utils.broker_session_refused import alert_unsent_order
from utils.db_sessions import releases_scoped_sessions, remove_all_scoped_sessions
from utils.event_bus import bus
from utils.logging import get_logger
from utils.order_outcome import may_be_sent
from utils.session import check_session_validity, get_exchange_date

logger = get_logger(__name__)

# Rate limiting configuration
WEBHOOK_RATE_LIMIT = os.getenv("WEBHOOK_RATE_LIMIT", "100 per minute")
STRATEGY_RATE_LIMIT = os.getenv("STRATEGY_RATE_LIMIT", "200 per minute")

chartink_bp = Blueprint("chartink_bp", __name__, url_prefix="/chartink")

# Initialize scheduler for time-based controls. Under the gthread worker the
# misfire grace is explicit: APScheduler's own is one second, so a square-off
# that reached a worker thread a little late was skipped with only a "was
# missed" line in the log, leaving the intraday position open. A late square-off
# is far better than none, and five minutes bounds how late it may be. The
# eventlet worker and the development server keep APScheduler's defaults, as
# before: gthread is opt-in, and an install that has not chosen it must see no
# change in when its jobs run.
SCHEDULER_JOB_DEFAULTS = {"coalesce": True, "max_instances": 1, "misfire_grace_time": 300}


def scheduler_job_defaults() -> dict:
    """The job defaults this runtime's scheduler is built with."""
    return dict(SCHEDULER_JOB_DEFAULTS) if runtime.gthread_active() else {}


scheduler = BackgroundScheduler(
    timezone=pytz.timezone("Asia/Kolkata"), job_defaults=scheduler_job_defaults()
)
scheduler.start()


def _shutdown_scheduler() -> None:
    """Pause, then stop, this module's scheduler on interpreter exit.

    Previously there was no shutdown path at all for this scheduler: on a dev
    reload (Werkzeug's reloader kills the child process on every code change)
    or a normal process exit, it just got torn down mid-flight with the
    ThreadPoolExecutor never told to stop. Pausing first narrows (does not
    fully close — see services/strategy_module/scheduler.py's shutdown() for
    the full explanation) the window for APScheduler's own known
    shutdown-vs-dispatch race, which otherwise logs a harmless but noisy
    "cannot schedule new futures after shutdown" from a job whose
    submit_job() call was already in flight.
    """
    try:
        if scheduler.running:
            scheduler.pause()
            scheduler.shutdown(wait=False)
    except Exception:
        logger.exception("Could not shut the Chartink scheduler down cleanly")


atexit.register(_shutdown_scheduler)

# Get base URL from environment or default to localhost
BASE_URL = os.getenv("HOST_SERVER", "http://127.0.0.1:5000")

# Valid exchanges
VALID_EXCHANGES = ["NSE", "BSE"]

# Separate queues for different order types
regular_order_queue = queue.Queue()  # For placeorder (up to 10/sec)
smart_order_queue = queue.Queue()  # For placesmartorder (1/sec)

# Order processor state
order_processor_running = False
order_processor_lock = threading.Lock()

# Rate limiting state for regular orders
last_regular_orders = deque(maxlen=10)  # Track last 10 regular order timestamps


def _place_in_process(endpoint, payload):
    """Place one queued order through the order services, without HTTP.

    Used under the gthread worker only. The queue used to post each order to
    this same server's /api/v1 endpoints, and under gthread that request needs
    a free thread from the pool this processor's own server is serving: with the
    pool held by long lived connections it waited, the post gave up after 30
    seconds and logged the order as failed, and the server could still execute
    it once a thread freed. The services are what those endpoints call, after
    the same schema validation, so the order itself is the same.

    Returns:
        (ok, detail): whether the order was accepted, and what to log if not.
    """
    from marshmallow import ValidationError

    try:
        if endpoint == "placesmartorder":
            from restx_api.schemas import SmartOrderSchema
            from services.place_smart_order_service import place_smart_order

            order_data = SmartOrderSchema().load(payload)
            api_key = order_data.pop("apikey", None)
            ok, response, _status = place_smart_order(order_data=order_data, api_key=api_key)
        else:
            from restx_api.schemas import OrderSchema
            from services.place_order_service import place_order

            order_data = OrderSchema().load(payload)
            api_key = order_data.get("apikey")
            ok, response, _status = place_order(order_data=order_data, api_key=api_key)
    except ValidationError as err:
        return False, str(err.messages)
    finally:
        # This thread has no request teardown, so it gives back the database
        # sessions each order bound.
        remove_all_scoped_sessions()
    message = response.get("message") if isinstance(response, dict) else response
    if not ok:
        # Fork (Trade D763): over HTTP, /api/v1 does this for itself.
        alert_unsent_order(message, api_key, payload)
    return bool(ok), message


def _place(endpoint, payload, asked=None):
    """Place one queued order. Returns (ok, detail) for the log.

    Under the gthread worker the order goes straight to the order service (see
    _place_in_process). Everywhere else it is posted to this server's own API
    exactly as it always has been.
    """
    refused = mode_change_refusal(asked)  # Fork (Trade D710): the queue can wait minutes
    if refused:
        return False, refused
    if asked:
        payload = {**payload, "require_analyze": True}
    if runtime.gthread_active():
        return _place_in_process(endpoint, payload)
    response = requests.post(f"{BASE_URL}/api/v1/{endpoint}", json=payload, timeout=30)
    return response.ok, response.text


def process_orders():
    """Background task to process orders from both queues with rate limiting"""
    global order_processor_running

    while True:
        try:
            # Process smart orders first (1 per second)
            try:
                smart_order = smart_order_queue.get_nowait()
                if smart_order is None:  # Poison pill
                    break

                if smart_order["endpoint"] == "close_own":
                    _close_own(**smart_order["payload"], asked=smart_order["analyze"])
                    time_module.sleep(1)  # Spaced like a smart order
                    continue

                try:
                    ok, detail = _place(
                        "placesmartorder", smart_order["payload"], smart_order.get("analyze")
                    )
                    if ok:
                        logger.info(
                            f"Smart order placed for {smart_order['payload']['symbol']} in strategy {smart_order['payload']['strategy']}"
                        )
                    else:
                        logger.error(
                            f"Error placing smart order for {smart_order['payload']['symbol']}: {detail}"
                        )
                except Exception as e:
                    logger.exception(f"Error placing smart order: {str(e)}")

                # Always wait 1 second after smart order
                time_module.sleep(1)
                continue  # Start next iteration

            except queue.Empty:
                pass  # No smart orders, continue to regular orders

            # Process regular orders (up to 10 per second)
            now = time()

            # Clean up old timestamps
            while last_regular_orders and now - last_regular_orders[0] > 1:
                last_regular_orders.popleft()

            # Process regular orders if under rate limit
            if len(last_regular_orders) < 10:
                try:
                    regular_order = regular_order_queue.get_nowait()
                    if regular_order is None:  # Poison pill
                        break

                    try:
                        ok, detail = _place(
                            "placeorder", regular_order["payload"], regular_order.get("analyze")
                        )
                        if ok:
                            logger.info(
                                f"Regular order placed for {regular_order['payload']['symbol']} in strategy {regular_order['payload']['strategy']}"
                            )
                            last_regular_orders.append(now)
                        else:
                            logger.error(
                                f"Error placing regular order for {regular_order['payload']['symbol']}: {detail}"
                            )
                    except Exception as e:
                        logger.exception(f"Error placing regular order: {str(e)}")

                except queue.Empty:
                    time_module.sleep(0.1)  # No orders to process
            else:
                # Rate limit hit, wait until next second
                time_module.sleep(0.1)

        except Exception as e:
            logger.exception(f"Error in order processor: {str(e)}")
            time_module.sleep(0.1)  # Prevent tight loop on error

    with order_processor_lock:
        order_processor_running = False


def ensure_order_processor():
    """Ensure order processor is running"""
    global order_processor_running

    with order_processor_lock:
        if not order_processor_running:
            order_processor_running = True
            thread = threading.Thread(target=process_orders, daemon=True)
            thread.start()


def queue_order(endpoint, payload):
    """Add order to appropriate processing queue"""
    ensure_order_processor()

    item = {"endpoint": endpoint, "payload": payload, "analyze": bool(get_analyze_mode())}
    if endpoint in ("placesmartorder", "close_own"):
        smart_order_queue.put(item)
    else:  # placeorder
        regular_order_queue.put(item)


def validate_strategy_times(start_time, end_time, squareoff_time):
    """Validate strategy time settings"""
    try:
        start = datetime.strptime(start_time, "%H:%M").time()
        end = datetime.strptime(end_time, "%H:%M").time()
        squareoff = datetime.strptime(squareoff_time, "%H:%M").time()

        if start >= end:
            return False, "Start time must be before end time"
        if end >= squareoff:
            return False, "End time must be before square off time"

        return True, None
    except ValueError:
        return False, "Invalid time format"


def validate_strategy_name(name):
    """Validate strategy name format"""
    if not name:
        return False, "Strategy name is required"

    # Add prefix if not present
    if not name.startswith("chartink_"):
        name = f"chartink_{name}"

    # Check for valid characters
    if not all(c.isalnum() or c in ["-", "_", " "] for c in name.replace("chartink_", "")):
        return (
            False,
            "Strategy name can only contain letters, numbers, spaces, hyphens and underscores",
        )

    return True, name


def schedule_squareoff(strategy_id):
    """Schedule squareoff for intraday strategy"""
    strategy = get_strategy(strategy_id)
    if not strategy or not strategy.is_intraday or not strategy.squareoff_time:
        return

    _add_squareoff_job(strategy_id, strategy.squareoff_time)


def _add_squareoff_job(strategy_id, squareoff_time) -> bool:
    """Put one strategy's square-off on the scheduler, replacing any it had."""
    try:
        hours, minutes = map(int, squareoff_time.split(":"))
        job_id = f"squareoff_{strategy_id}"

        # Remove existing job if any
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

        # Add new job
        scheduler.add_job(
            squareoff_positions,
            "cron",
            hour=hours,
            minute=minutes,
            args=[strategy_id],
            id=job_id,
            timezone=pytz.timezone("Asia/Kolkata"),
            # APScheduler's own grace is one second, under which a late wake skips the exit.
            misfire_grace_time=SCHEDULER_JOB_DEFAULTS["misfire_grace_time"],
        )
        logger.info(f"Scheduled squareoff for strategy {strategy_id} at {hours}:{minutes}")
        return True
    except Exception as e:
        logger.exception(f"Error scheduling squareoff for strategy {strategy_id}: {str(e)}")
        return False


# ---------------------------------------------------------------------------
# Putting the square-off times back after a restart
# ---------------------------------------------------------------------------
#
# The scheduler keeps its jobs in memory, and a square-off job was only ever
# added when a strategy was created. So after any restart of the server no
# intraday Chartink strategy was squared off at its square-off time any more,
# however long ago it was created. restore_squareoff_jobs puts back the job of
# every active intraday strategy that has a square-off time. It runs once, from
# a scheduled attempt shortly after startup (retried until the database
# answers) and, should that not have happened yet, from the first request to any
# Chartink route.
#
# Only under the gthread worker. Putting the jobs back sends real closing orders
# that an eventlet install has never sent after a restart, and gthread is opt-in:
# an install that has not chosen it must see no change. Under eventlet and on the
# development server nothing here is booked and nothing is restored.

#: Seconds after startup before the first attempt, then between attempts.
_SQUAREOFF_RESTORE_DELAY_SECONDS = 30
_SQUAREOFF_RESTORE_RETRY_SECONDS = 60
#: Attempts before giving up and saying so in the log.
_SQUAREOFF_RESTORE_ATTEMPTS = 30
_SQUAREOFF_RESTORE_JOB_ID = "chartink_restore_squareoffs"

# Single flight. The flag is set last, and only once the strategies were read.
_squareoff_restore_lock = threading.Lock()
_squareoffs_restored = False


def restore_squareoff_jobs(any_runtime: bool = False) -> bool:
    """Put back the square-off job of every active intraday strategy. True once done.

    Does nothing outside the gthread worker (see the note above), unless
    ``any_runtime``: fork, app.py restores at boot under every runtime. A strategy
    that already has its job (created since this server started) is left as it
    is. A strategy that is turned off gets no job: a square-off closes the whole
    net position in each mapped symbol, including one the trader opened by hand
    or through another strategy, so a restart must never start closing positions
    in the name of a strategy the trader turned off. Turning it back on puts its
    square-off back (see _restore_squareoff_on_activation).

    Returns:
        True when the jobs are in place (now or by an earlier call), or when this
        runtime does not restore them. False when the strategies could not be
        read yet and a later call should try again.
    """
    global _squareoffs_restored
    if any_runtime:  # the one call of each server start
        _report_unconfirmed_exits()
    if not (any_runtime or runtime.gthread_active()):
        return True
    if _squareoffs_restored:
        return True
    with _squareoff_restore_lock:
        if _squareoffs_restored:
            return True
        try:
            strategies = ChartinkStrategy.query.all()
        except Exception as error:
            # get_all_strategies answers an empty list on failure, which would
            # read as "nothing to restore" and never be retried. Expected while
            # the database is still being set up at startup, so a warning; the
            # attempt that gives up logs an error.
            logger.warning(
                "Could not read the Chartink strategies to put their square-off times "
                f"back yet; will try again ({type(error).__name__})"
            )
            try:
                db_session.rollback()
            except Exception:
                logger.debug("Rolling back the Chartink session failed")
            return False

        restored = 0
        all_registered = True
        for strategy in strategies:
            if not strategy.is_intraday or not strategy.squareoff_time:
                continue
            if not strategy.is_active:
                continue
            if scheduler.get_job(f"squareoff_{strategy.id}") is not None:
                continue
            if _add_squareoff_job(strategy.id, strategy.squareoff_time):
                restored += 1
                _report_passed_squareoff(strategy)
            else:
                all_registered = False

        _squareoffs_restored = all_registered
        if restored:
            logger.info(f"Put back the square-off time of {restored} Chartink strategies")
        return all_registered


def _report_unconfirmed_exits() -> None:
    """Tell the owner, once per server start, of today's exits that never got an answer."""
    try:
        rows = chartink_db.unconfirmed_exits(get_exchange_date())
        by_strategy = defaultdict(list)
        for row in rows:
            by_strategy[row.strategy_id, row.user_id, row.strategy_name].append(
                f"{row.symbol}: a closing order for {row.quantity} was sent and no answer is "
                "recorded; it may be at the broker and will not be sent again today"
            )
        for (_id, user_id, name), left in by_strategy.items():
            owner = SimpleNamespace(user_id=user_id, name=name)
            _tell_left_open(owner, "; ".join(left), "exit before the restart")
    except Exception:
        logger.exception("Could not report the Chartink exits that got no answer")
    finally:
        chartink_db.db_session.remove()


def _report_passed_squareoff(strategy) -> None:
    """Say that today's square-off will not be made: the server started after its time.

    Nothing is sent: it may have gone out before the restart.
    """
    now = datetime.now(pytz.timezone("Asia/Kolkata"))
    if now.weekday() < 5 and now.strftime("%H:%M") >= strategy.squareoff_time.zfill(5):
        logger.error(
            f"The {strategy.squareoff_time} square-off of Chartink strategy {strategy.name} "
            "has passed for today and will not be made by this server start. "
            "Check its positions and close any that are still open."
        )


@releases_scoped_sessions
def _restore_squareoffs_on_schedule(attempt=1):
    """The scheduled attempt. Tries again later until the database answers."""
    if restore_squareoff_jobs():
        return
    if attempt >= _SQUAREOFF_RESTORE_ATTEMPTS:
        logger.error(
            "The square-off times of the Chartink intraday strategies could not be put back "
            "after the restart. Open the Chartink page to try again; until then those "
            "positions are not squared off automatically."
        )
        return
    try:
        scheduler.add_job(
            _restore_squareoffs_on_schedule,
            "date",
            run_date=datetime.now(pytz.timezone("Asia/Kolkata"))
            + timedelta(seconds=_SQUAREOFF_RESTORE_RETRY_SECONDS),
            args=[attempt + 1],
            id=_SQUAREOFF_RESTORE_JOB_ID,
            replace_existing=True,
        )
    except Exception:
        logger.exception("Could not schedule another attempt to restore Chartink square-offs")


def _restore_squareoff_on_activation(strategy) -> None:
    """Under gthread, give a strategy that was turned back on its square-off job.

    The restore skips strategies that were off at startup, so without this a
    strategy turned on after a restart would never be squared off. A strategy
    turned off keeps its job, as it always has on a server that never restarted.
    """
    if not runtime.gthread_active():
        return
    if not strategy or not strategy.is_active:
        return
    if not strategy.is_intraday or not strategy.squareoff_time:
        return
    if scheduler.get_job(f"squareoff_{strategy.id}") is None:
        _add_squareoff_job(strategy.id, strategy.squareoff_time)


@chartink_bp.before_request
def _ensure_squareoffs_restored():
    """The fallback: the first Chartink request after startup restores them."""
    if not _squareoffs_restored and runtime.gthread_active():
        restore_squareoff_jobs()


if runtime.gthread_active():
    try:
        scheduler.add_job(
            _restore_squareoffs_on_schedule,
            "date",
            run_date=datetime.now(pytz.timezone("Asia/Kolkata"))
            + timedelta(seconds=_SQUAREOFF_RESTORE_DELAY_SECONDS),
            id=_SQUAREOFF_RESTORE_JOB_ID,
            replace_existing=True,
        )
    except Exception:
        logger.exception("Could not schedule the restore of Chartink square-off times")


@releases_scoped_sessions
def squareoff_positions(strategy_id):
    """Square off what an intraday strategy opened (Trade D944)."""
    from services.scheduler_run_log_buffer import append_log

    job_id = f"squareoff_{strategy_id}"
    append_log(job_id, f"starting squareoff for strategy {strategy_id}")
    try:
        strategy = get_strategy(strategy_id)
        if not strategy or not strategy.is_intraday:
            append_log(
                job_id, f"skipped: strategy not found or not intraday for strategy {strategy_id}"
            )
            return
        if not get_api_key_for_tradingview(strategy.user_id):
            logger.error(f"No API key found for strategy {strategy_id}")
            append_log(job_id, f"failed: no API key for strategy {strategy_id}")
            _tell_left_open(strategy, "everything, as there is no API key to close it with")
            return
        # Queued behind the exits already waiting, so what they close is not closed twice.
        queue_order("close_own", {"strategy_id": strategy_id})
        append_log(job_id, "squareoff queued")
    except Exception as e:
        logger.exception(f"Error in squareoff_positions for strategy {strategy_id}: {str(e)}")
        append_log(job_id, f"failed: {e}")


#: An order in one of these can fill no more. Any other status, known or not, still waits.
_ENDED = ("complete", "rejected", "cancelled", "canceled")

_MAY_BE_AT_BROKER = "an earlier exit may already be at the broker, so none was sent"


def _waiting_exits(strategy, api_key, mode):
    """``(still to fill by (contract, side), its broker orders, why it is not known by contract)``.

    What the strategy's own orders still have to do, at the broker or in the Action Center.
    Raises when either cannot be read.
    """
    from services.orderbook_service import get_orderbook

    waiting, named, unknown = defaultdict(float), defaultdict(list), {}
    orders = get_strategy_orders(strategy.user_id, strategy.name, mode)
    if orders:
        ok, answer, _status = get_orderbook(api_key=api_key)
        if not ok:
            raise RuntimeError(answer.get("message") or "no order book")
        rows = {str(row.get("orderid")): row for row in answer["data"]["orders"]}
        for order in orders:
            contract = position_contract(order["symbol"], order["exchange"], order["product"], mode)
            row = rows.get(order["orderid"])
            if row is None:
                # An earlier day's day order is over; one of today must be listed.
                if order["placed_today"]:
                    unknown[contract] = (
                        "an order of this strategy is not in the order book, so it cannot be "
                        "told whether an exit still waits"
                    )
            elif str(row.get("order_status") or "").strip().lower() not in _ENDED:
                # What the book booked is already off the strategy's figure; in Live
                # what it has not is netted from the order book by `strategy_positions`.
                done = order["booked_quantity"]
                if not done and mode == LIVE:
                    done = float(row.get("filled_quantity") or 0)
                side = str(row.get("action") or "").upper()
                left = max(float(row.get("quantity") or 0) - done, 0.0)
                waiting[contract, side] += left
                if left:
                    kind = str(row.get("pricetype") or "").upper()
                    named[contract, side].append(f"{order['orderid']} {kind}".strip())
    for data in action_center_db.get_unsent_orders(strategy.user_id):
        if data.get("strategy") != strategy.name:
            continue
        # Queued in the other mode, approving it is refused.
        if data.get("queued_analyze") in (True, False):
            if data["queued_analyze"] != (mode == SANDBOX):
                continue
        # A basket waits leg by leg; every other order names its symbol itself.
        for leg in data.get("orders") or [data]:
            if not leg.get("symbol"):
                continue
            contract = position_contract(
                leg["symbol"], leg["exchange"], leg.get("product") or "MIS", mode
            )
            if data.get("unconfirmed"):
                unknown[contract] = _MAY_BE_AT_BROKER
            elif "position_size" in leg:
                unknown[contract] = (
                    "a smart order of this strategy waits in the Action Center, and what it "
                    "will buy or sell is not known until it is sent"
                )
            else:
                waiting[contract, str(leg.get("action") or "").upper()] += float(leg["quantity"])
    return waiting, named, unknown


def _close_own(strategy_id, asked, alert=None, symbols=None):
    """Close what the strategy itself opened and the account still holds, never more.

    The one exit of a Chartink strategy: the square-off (every mapped symbol) and the SELL
    and COVER alerts (``alert``, on their ``symbols``; Trade D941). A target of no position would close whatever is held on a mapped symbol, the strategy's
    or not. The strategy book says what is the strategy's. An exit of its own that still
    waits is not sent again (Trade D949). Where either is not known, nothing is sent, and the trader is
    told what was left open.
    """
    from services.scheduler_run_log_buffer import append_log

    what = f"{alert} alert" if alert else "square-off"
    strategy, left, sent = None, [], 0
    closed = []  # (symbol, exchange, product, closing side, left open) of the exits sent
    try:
        strategy = get_strategy(strategy_id)
        if not strategy:
            return
        api_key = get_api_key_for_tradingview(strategy.user_id)
        mappings = [
            m
            for m in get_symbol_mappings(strategy_id)
            if symbols is None or m.chartink_symbol in symbols
        ]
        mode = SANDBOX if get_analyze_mode() else LIVE
        try:
            account, held = _holdings(strategy, api_key, mode)
            waiting, named, unknown = _waiting_exits(strategy, api_key, mode)
        except Exception as e:
            logger.exception(f"{what} of strategy {strategy_id}: holdings could not be read")
            names = ", ".join(sorted({m.chartink_symbol for m in mappings}))
            left.append(f"{names}: what is held could not be read ({e}); nothing was sent")
            return
        # The book knows a strategy by its name only.
        twins = any(
            s.id != strategy.id and s.name == strategy.name
            for s in get_user_strategies(strategy.user_id)
        )
        done = set()
        for mapping in mappings:
            symbol, exchange, product = (
                mapping.chartink_symbol,
                mapping.exchange,
                mapping.product_type,
            )
            contract = position_contract(symbol, exchange, product, mode)
            position = account.get(contract, 0.0)
            if contract in done or not position:
                continue
            done.add(contract)
            side = "SELL" if position > 0 else "BUY"
            try:
                unconfirmed = chartink_db.exit_is_unconfirmed(
                    strategy.id, contract, mode, get_exchange_date()
                )
            except Exception as e:
                logger.exception(f"{what} of strategy {strategy_id}: sent exits could not be read")
                left.append(
                    f"{symbol} {position:g}: it could not be checked whether an exit was already "
                    f"sent ({e}), so none was sent"
                )
                continue
            if unconfirmed or contract in unknown:
                why = _MAY_BE_AT_BROKER if unconfirmed else unknown[contract]
                left.append(f"{symbol} {position:g}: {why}")
                continue
            pending = waiting.get((contract, side), 0.0)
            if pending:
                orders = ", ".join(named.get((contract, side), []))
                note = (
                    f"{symbol}: an exit of this strategy for {pending:g} is still waiting (order "
                    f"book or Action Center{': ' + orders if orders else ''}), so that much was "
                    "not sent again"
                )
                if not alert:  # nothing later closes it (Trade D949: not cancelled either)
                    note += (
                        "; the square-off did not cancel it and it may never fill, so cancel it "
                        "and close by hand to be flat today"
                    )
                left.append(note)
            legs = [
                leg
                for leg in held["legs"] + held["undecided"]
                if leg["strategy"] == strategy.name
                and position_contract(leg["symbol"], leg["exchange"], leg["product"], mode)
                == contract
            ]
            # An undecided leg has no "confirmed": it may be of the other mode.
            if twins or not all(leg.get("confirmed") for leg in legs):
                left.append(
                    f"{symbol} {position:g}: OpenAlgo cannot tell what this strategy opened"
                )
                continue
            own = sum(leg["quantity"] for leg in legs)
            mine = min(abs(own), abs(position)) if own * position > 0 else 0.0
            # What waits comes off the strategy's figure and off what the account can give.
            close = 0.0
            if own * position > 0:
                close = max(min(abs(own), abs(position)) - pending, 0.0)
            if close:
                payload = {
                    "apikey": api_key,
                    "strategy": strategy.name,
                    "symbol": symbol,
                    "exchange": exchange,
                    "action": side,
                    "product": product,
                    "pricetype": "MARKET",
                    "quantity": f"{close:.10g}",
                }
                # Recorded before the send: a restart before the answer must not resend it.
                try:
                    chartink_db.remember_exit(
                        strategy, contract, mode, payload["quantity"], get_exchange_date()
                    )
                except Exception as e:
                    logger.exception(f"{what} of strategy {strategy_id}: {symbol} not recorded")
                    left.append(
                        f"{symbol} {position:g}: the closing order could not be recorded ({e}), "
                        "so it was not sent"
                    )
                    continue
                try:
                    ok, detail = _place("placeorder", payload, asked)
                    maybe = not ok and may_be_sent(detail)
                except Exception as e:
                    logger.exception(f"{what} of strategy {strategy_id}: no answer for {symbol}")
                    ok, detail, maybe = False, e, True
                if not maybe:
                    try:
                        chartink_db.forget_exit(strategy.id, contract, mode)
                    except Exception:  # stays unconfirmed: blocked and told, never resent
                        logger.exception(f"Could not clear the sent exit of {symbol}")
                if maybe:
                    left.append(
                        f"{symbol} {position:g}: the closing order may already be at the broker "
                        f"({detail}); it will not be sent again today"
                    )
                    continue
                if not ok:
                    left.append(f"{symbol} {position:g}: the closing order failed ({detail})")
                    continue
                sent += 1
                if "queued for approval" not in str(detail):  # Semi-Auto: still open
                    closed.append((symbol, exchange, product, side, abs(position) - close))
                time_module.sleep(0.1)  # Under the order API's 10 a second
            rest = abs(position) - max(mine, pending)
            if rest > 0:
                signed = rest if position > 0 else -rest
                left.append(f"{symbol} {signed:g}: not opened by this strategy")
    except Exception as e:
        logger.exception(f"Error in the {what} of strategy {strategy_id}: {str(e)}")
        left.append(f"the {what} failed ({e}); check what is still open")
    finally:
        if strategy:
            if alert:
                logger.info(f"{what} of strategy {strategy_id}: {sent} closing order(s) sent")
            else:
                append_log(f"squareoff_{strategy_id}", f"squareoff completed: {sent} order(s) sent")
            resting = _resting_behind(api_key, mode, closed) if closed else ""
            if left or resting:
                _tell_left_open(strategy, "; ".join(left), what, resting)
        # This thread has no request teardown.
        remove_all_scoped_sessions()


def _holdings(strategy, api_key, mode):
    """``(account positions by contract, what the strategy book says is whose)``."""
    from services.position_strategies_service import strategy_positions
    from services.positionbook_service import get_positionbook

    broker = get_auth_token_broker(api_key)[1]
    held = strategy_positions(strategy.user_id, mode, broker, settle=True)
    ok, answer, _status = get_positionbook(api_key=api_key)
    if not ok:
        raise RuntimeError(answer.get("message") or "no position book")
    account = {}
    for row in answer.get("data") or []:
        contract = position_contract(row["symbol"], row["exchange"], row["product"], mode)
        account[contract] = account.get(contract, 0.0) + float(row["quantity"] or 0)
    return account, held


def _resting_behind(api_key, mode, closed):
    """Fork (Trade D696): the stops, targets and GTTs the sent exits leave resting. Cancels nothing."""
    from services.reduce_only_service import leftover_stops

    try:
        auth_token, broker = get_auth_token_broker(api_key)
        book = (api_key, auth_token, broker, mode == SANDBOX)
        whole = [
            (symbol, exchange, product)
            for symbol, exchange, product, _side, rest in closed
            if rest <= 0
        ]
        texts = [leftover_stops(*book, "", "", "", legs=whole)] if whole else []
        texts += [
            leftover_stops(*book, symbol, exchange, product, side=side, remaining=rest)
            for symbol, exchange, product, side, rest in closed
            if rest > 0
        ]
        return "".join(texts).strip()
    except Exception:
        logger.exception("Resting stops behind a Chartink exit could not be read")
        return "Resting stops and GTTs could not be read: check for one on what was just closed."


def _tell_left_open(strategy, left, what="square-off", resting=""):
    text = f"The {what} of Chartink strategy {strategy.name}"
    if left:
        text += (
            f" left open: {left}. "
            "Check your order book and Action Center, then close what you do not want to keep."
        )
    else:
        text += " closed what it opened."
    if resting:
        text = f"{text} {resting}"
    logger.warning(text)
    bus.publish(
        NeedsYouEvent(
            username=strategy.user_id,
            bot="OpenAlgo",
            kind="engine",
            origin="engine",
            subject=f"Chartink {what} left positions open"
            if left
            else f"Chartink {what} left orders resting",
            text=text,
        )
    )


@chartink_bp.route("/")
@check_session_validity
def index():
    """List all strategies"""
    user_id = session.get("user")
    if not user_id:
        flash("Session expired. Please login again.", "error")
        return redirect(url_for("auth.login"))

    strategies = get_user_strategies(user_id)  # Get only user's strategies
    return render_template("chartink/index.html", strategies=strategies)


@chartink_bp.route("/new", methods=["GET", "POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def new_strategy():
    """Create new strategy"""
    if request.method == "POST":
        try:
            # Get user_id from session
            user_id = session.get("user")
            if not user_id:
                logger.error("No user_id found in session")
                flash("Session expired. Please login again.", "error")
                return redirect(url_for("auth.login"))

            # Validate strategy name
            name = request.form.get("name", "").strip()
            is_valid_name, name_result = validate_strategy_name(name)
            if not is_valid_name:
                flash(name_result, "error")
                return redirect(url_for("chartink_bp.new_strategy"))
            name = name_result  # Use the validated and prefixed name

            is_intraday = request.form.get("type") == "intraday"
            start_time = request.form.get("start_time") if is_intraday else None
            end_time = request.form.get("end_time") if is_intraday else None
            squareoff_time = request.form.get("squareoff_time") if is_intraday else None

            if is_intraday:
                if not all([start_time, end_time, squareoff_time]):
                    flash("All time fields are required for intraday strategy", "error")
                    return redirect(url_for("chartink_bp.new_strategy"))

                # Validate time settings
                is_valid, error_msg = validate_strategy_times(start_time, end_time, squareoff_time)
                if not is_valid:
                    flash(error_msg, "error")
                    return redirect(url_for("chartink_bp.new_strategy"))

            # Generate unique webhook ID
            webhook_id = str(uuid.uuid4())

            # Create strategy with user ID
            strategy = create_strategy(
                name=name,
                webhook_id=webhook_id,
                user_id=user_id,
                is_intraday=is_intraday,
                start_time=start_time,
                end_time=end_time,
                squareoff_time=squareoff_time,
            )

            if strategy:
                # Schedule squareoff if intraday
                if is_intraday and squareoff_time:
                    schedule_squareoff(strategy.id)

                flash("Strategy created successfully", "success")
                return redirect(url_for("chartink_bp.view_strategy", strategy_id=strategy.id))
            else:
                flash("Error creating strategy", "error")
        except Exception as e:
            logger.exception(f"Error creating strategy: {str(e)}")
            flash("Error creating strategy", "error")

        return redirect(url_for("chartink_bp.new_strategy"))

    return render_template("chartink/new_strategy.html")


@chartink_bp.route("/<int:strategy_id>")
@check_session_validity
def view_strategy(strategy_id):
    """View strategy details"""
    user_id = session.get("user")
    if not user_id:
        flash("Session expired. Please login again.", "error")
        return redirect(url_for("auth.login"))

    strategy = get_strategy(strategy_id)
    if not strategy:
        abort(404)

    # Check if strategy belongs to user
    if strategy.user_id != user_id:
        abort(403)

    symbol_mappings = get_symbol_mappings(strategy_id)
    return render_template(
        "chartink/view_strategy.html", strategy=strategy, symbol_mappings=symbol_mappings
    )


@chartink_bp.route("/<int:strategy_id>/delete", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def delete_strategy_route(strategy_id):
    """Delete a strategy"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "error": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "error": "Strategy not found"}), 404

    # Check if strategy belongs to user
    if strategy.user_id != user_id:
        return jsonify({"status": "error", "error": "Unauthorized"}), 403

    try:
        # Remove squareoff job if exists
        job_id = f"squareoff_{strategy_id}"
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

        # Delete strategy and its mappings
        if delete_strategy(strategy_id):
            return jsonify({"status": "success"})
        else:
            return jsonify({"status": "error", "error": "Failed to delete strategy"}), 500
    except Exception as e:
        logger.exception(f"Error deleting strategy {strategy_id}: {str(e)}")
        return jsonify({"status": "error", "error": str(e)}), 500


@chartink_bp.route("/<int:strategy_id>/configure", methods=["GET", "POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def configure_symbols(strategy_id):
    """Configure symbols for strategy"""
    user_id = session.get("user")
    if not user_id:
        flash("Session expired. Please login again.", "error")
        return redirect(url_for("auth.login"))

    strategy = get_strategy(strategy_id)
    if not strategy:
        abort(404)

    # Check if strategy belongs to user
    if strategy.user_id != user_id:
        abort(403)

    if request.method == "POST":
        try:
            # Get data from either JSON or form
            if request.is_json:
                data = request.get_json()
            else:
                data = request.form.to_dict()

            logger.info(f"Received data: {data}")

            # Handle bulk symbols
            if "symbols" in data:
                symbols_text = data.get("symbols")
                mappings = []

                for line in symbols_text.strip().split("\n"):
                    if not line.strip():
                        continue

                    parts = line.strip().split(",")
                    if len(parts) != 4:
                        raise ValueError(f"Invalid format in line: {line}")

                    symbol, exchange, quantity, product = parts
                    if exchange not in VALID_EXCHANGES:
                        raise ValueError(f"Invalid exchange: {exchange}")

                    mappings.append(
                        {
                            "chartink_symbol": symbol.strip(),
                            "exchange": exchange.strip(),
                            "quantity": int(quantity),
                            "product_type": product.strip(),
                        }
                    )

                if mappings:
                    bulk_add_symbol_mappings(strategy_id, mappings)
                    return jsonify({"status": "success"})

            # Handle single symbol
            else:
                symbol = data.get("symbol")
                exchange = data.get("exchange")
                quantity = data.get("quantity")
                product_type = data.get("product_type")

                logger.info(
                    f"Processing single symbol: symbol={symbol}, exchange={exchange}, quantity={quantity}, product_type={product_type}"
                )

                if not all([symbol, exchange, quantity, product_type]):
                    missing = []
                    if not symbol:
                        missing.append("symbol")
                    if not exchange:
                        missing.append("exchange")
                    if not quantity:
                        missing.append("quantity")
                    if not product_type:
                        missing.append("product_type")
                    raise ValueError(f"Missing required fields: {', '.join(missing)}")

                if exchange not in VALID_EXCHANGES:
                    raise ValueError(f"Invalid exchange: {exchange}")

                try:
                    quantity = int(quantity)
                except ValueError:
                    raise ValueError("Quantity must be a valid number")

                if quantity <= 0:
                    raise ValueError("Quantity must be greater than 0")

                mapping = add_symbol_mapping(
                    strategy_id=strategy_id,
                    chartink_symbol=symbol,
                    exchange=exchange,
                    quantity=quantity,
                    product_type=product_type,
                )

                if mapping:
                    return jsonify({"status": "success"})
                else:
                    raise ValueError("Failed to add symbol mapping")

        except Exception as e:
            error_msg = str(e)
            logger.exception(f"Error configuring symbols: {error_msg}")
            return jsonify({"status": "error", "error": error_msg}), 400

    symbol_mappings = get_symbol_mappings(strategy_id)
    return render_template(
        "chartink/configure_symbols.html",
        strategy=strategy,
        symbol_mappings=symbol_mappings,
        exchanges=VALID_EXCHANGES,
    )


@chartink_bp.route("/<int:strategy_id>/symbol/<int:mapping_id>/delete", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def delete_symbol(strategy_id, mapping_id):
    """Delete symbol mapping"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "error": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy or strategy.user_id != user_id:
        return jsonify({"status": "error", "error": "Strategy not found"}), 404

    try:
        delete_symbol_mapping(mapping_id)
        return jsonify({"status": "success"})
    except Exception as e:
        logger.exception(f"Error deleting symbol mapping: {str(e)}")
        return jsonify({"status": "error", "error": str(e)}), 400


@chartink_bp.route("/<int:strategy_id>/toggle", methods=["POST"])
@check_session_validity
def toggle_strategy_route(strategy_id):
    """Toggle strategy active status"""
    user_id = session.get("user")
    if not user_id:
        flash("Session expired. Please login again.", "error")
        return redirect(url_for("auth.login"))

    strategy = get_strategy(strategy_id)
    if not strategy or strategy.user_id != user_id:
        abort(404)

    try:
        strategy = toggle_strategy(strategy_id)
        if strategy:
            _restore_squareoff_on_activation(strategy)
            status = "activated" if strategy.is_active else "deactivated"
            flash(f"Strategy {status} successfully", "success")
        else:
            flash("Error toggling strategy", "error")
    except Exception as e:
        logger.exception(f"Error toggling strategy: {str(e)}")
        flash("Error toggling strategy", "error")

    return redirect(url_for("chartink_bp.view_strategy", strategy_id=strategy_id))


@chartink_bp.route("/search")
@check_session_validity
def search_symbols():
    """Search symbols endpoint"""
    query = request.args.get("q", "").strip()
    exchange = request.args.get("exchange")

    if not query:
        return jsonify({"results": []})

    results = enhanced_search_symbols(query, exchange)
    return jsonify(
        {
            "results": [
                {"symbol": result.symbol, "name": result.name, "exchange": result.exchange}
                for result in results
            ]
        }
    )


# =============================================================================
# JSON API Endpoints for React Frontend
# =============================================================================


@chartink_bp.route("/api/strategies")
@check_session_validity
def api_get_strategies():
    """API: Get all strategies for current user as JSON"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategies = get_user_strategies(user_id)
    return jsonify(
        {
            "strategies": [
                {
                    "id": s.id,
                    "name": s.name,
                    "webhook_id": s.webhook_id,
                    "is_active": s.is_active,
                    "is_intraday": s.is_intraday,
                    "start_time": s.start_time,
                    "end_time": s.end_time,
                    "squareoff_time": s.squareoff_time,
                    "created_at": s.created_at.isoformat() if s.created_at else None,
                    "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                }
                for s in strategies
            ]
        }
    )


@chartink_bp.route("/api/strategy/<int:strategy_id>")
@check_session_validity
def api_get_strategy(strategy_id):
    """API: Get single strategy with mappings as JSON"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "message": "Strategy not found"}), 404

    if strategy.user_id != user_id:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    mappings = get_symbol_mappings(strategy_id)

    return jsonify(
        {
            "strategy": {
                "id": strategy.id,
                "name": strategy.name,
                "webhook_id": strategy.webhook_id,
                "is_active": strategy.is_active,
                "is_intraday": strategy.is_intraday,
                "start_time": strategy.start_time,
                "end_time": strategy.end_time,
                "squareoff_time": strategy.squareoff_time,
                "created_at": strategy.created_at.isoformat() if strategy.created_at else None,
                "updated_at": strategy.updated_at.isoformat() if strategy.updated_at else None,
            },
            "mappings": [
                {
                    "id": m.id,
                    "chartink_symbol": m.chartink_symbol,
                    "exchange": m.exchange,
                    "quantity": m.quantity,
                    "product_type": m.product_type,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in mappings
            ],
        }
    )


@chartink_bp.route("/api/strategy", methods=["POST"])
@check_session_validity
@limiter.limit(STRATEGY_RATE_LIMIT)
def api_create_strategy():
    """API: Create new strategy (JSON)"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    try:
        data = request.get_json()
        if not data:
            return jsonify({"status": "error", "message": "No data provided"}), 400

        name = data.get("name", "").strip()
        strategy_type = data.get("strategy_type", "intraday")
        start_time = data.get("start_time")
        end_time = data.get("end_time")
        squareoff_time = data.get("squareoff_time")

        # Validate strategy name
        is_valid_name, name_result = validate_strategy_name(name)
        if not is_valid_name:
            return jsonify({"status": "error", "message": name_result}), 400
        name = name_result

        is_intraday = strategy_type == "intraday"

        if is_intraday:
            if not all([start_time, end_time, squareoff_time]):
                return jsonify(
                    {
                        "status": "error",
                        "message": "All time fields are required for intraday strategy",
                    }
                ), 400

            is_valid, error_msg = validate_strategy_times(start_time, end_time, squareoff_time)
            if not is_valid:
                return jsonify({"status": "error", "message": error_msg}), 400
        else:
            start_time = end_time = squareoff_time = None

        webhook_id = str(uuid.uuid4())

        strategy = create_strategy(
            name=name,
            webhook_id=webhook_id,
            user_id=user_id,
            is_intraday=is_intraday,
            start_time=start_time,
            end_time=end_time,
            squareoff_time=squareoff_time,
        )

        if strategy:
            if is_intraday and squareoff_time:
                schedule_squareoff(strategy.id)

            return jsonify({"status": "success", "data": {"strategy_id": strategy.id}})
        else:
            return jsonify({"status": "error", "message": "Failed to create strategy"}), 500

    except Exception as e:
        logger.exception(f"Error creating strategy via API: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@chartink_bp.route("/api/strategy/<int:strategy_id>/toggle", methods=["POST"])
@check_session_validity
def api_toggle_strategy(strategy_id):
    """API: Toggle strategy active status (JSON)"""
    user_id = session.get("user")
    if not user_id:
        return jsonify({"status": "error", "message": "Session expired"}), 401

    strategy = get_strategy(strategy_id)
    if not strategy:
        return jsonify({"status": "error", "message": "Strategy not found"}), 404

    if strategy.user_id != user_id:
        return jsonify({"status": "error", "message": "Unauthorized"}), 403

    try:
        updated_strategy = toggle_strategy(strategy_id)
        if updated_strategy:
            _restore_squareoff_on_activation(updated_strategy)
            return jsonify({"status": "success", "data": {"is_active": updated_strategy.is_active}})
        else:
            return jsonify({"status": "error", "message": "Failed to toggle strategy"}), 500
    except Exception as e:
        logger.exception(f"Error toggling strategy via API: {str(e)}")
        return jsonify({"status": "error", "message": str(e)}), 500


@chartink_bp.route("/webhook/<webhook_id>", methods=["POST"])
@limiter.limit(WEBHOOK_RATE_LIMIT)
def webhook(webhook_id):
    """Handle webhook from Chartink"""
    dedupe_key = None
    try:
        # Get strategy by webhook ID
        strategy = get_strategy_by_webhook_id(webhook_id)
        if not strategy:
            logger.error(f"Strategy not found for webhook ID: {webhook_id}")
            return jsonify({"status": "error", "error": "Invalid webhook ID"}), 404

        if not strategy.is_active:
            logger.info(f"Strategy {strategy.id} is inactive, ignoring webhook")
            return jsonify({"status": "success", "message": "Strategy is inactive"})

        # Parse webhook data
        data = request.get_json()
        if not data:
            logger.error(f"No data received in webhook for strategy {strategy.id}")
            return jsonify({"status": "error", "error": "No data received"}), 400

        logger.info(f"Received webhook data: {data}")

        # Determine action from scan name first to apply correct time checks
        scan_name = data.get("scan_name", "").upper()
        if "BUY" in scan_name:
            action = "BUY"
            use_smart_order = False
            is_entry_order = True
        elif "SELL" in scan_name:
            action = "SELL"
            use_smart_order = True
            is_entry_order = False
        elif "SHORT" in scan_name:
            action = "SELL"  # For short entry
            use_smart_order = False
            is_entry_order = True
        elif "COVER" in scan_name:
            action = "BUY"  # For short cover
            use_smart_order = True
            is_entry_order = False
        else:
            error_msg = "No valid action keyword (BUY/SELL/SHORT/COVER) found in scan name"
            logger.error(error_msg)
            return jsonify({"status": "error", "error": error_msg}), 400

        # Time validations for intraday strategies
        if strategy.is_intraday:
            current_time = datetime.now(pytz.timezone("Asia/Kolkata")).time()

            # Convert strategy times to time objects
            start_time = datetime.strptime(strategy.start_time, "%H:%M").time()
            end_time = datetime.strptime(strategy.end_time, "%H:%M").time()
            squareoff_time = datetime.strptime(strategy.squareoff_time, "%H:%M").time()

            # Check if before start time for all orders
            if current_time < start_time:
                logger.info(f"Strategy {strategy.id} received webhook before start time, ignoring")
                return jsonify(
                    {"status": "error", "error": "Cannot place orders before start time"}
                ), 400

            # Check if after squareoff time for all orders
            if current_time >= squareoff_time:
                logger.info(
                    f"Strategy {strategy.id} received webhook after squareoff time, ignoring"
                )
                return jsonify(
                    {"status": "error", "error": "Cannot place orders after squareoff time"}
                ), 400

            # For entry orders (BUY/SHORT), check end time
            if is_entry_order and current_time >= end_time:
                logger.info(f"Strategy {strategy.id} received entry order after end time, ignoring")
                return jsonify(
                    {"status": "error", "error": "Cannot place entry orders after end time"}
                ), 400

        # Get symbols and trigger prices
        symbols = data.get("stocks", "").split(",")
        trigger_prices = data.get("trigger_prices", "").split(",")

        if not symbols:
            logger.error("No symbols received in webhook")
            return jsonify({"status": "error", "error": "No symbols received"}), 400

        # Get symbol mappings
        mappings = get_symbol_mappings(strategy.id)
        if not mappings:
            logger.error(f"No symbol mappings found for strategy {strategy.id}")
            return jsonify({"status": "error", "error": "No symbol mappings configured"}), 400

        mapping_dict = {m.chartink_symbol: m for m in mappings}

        # Get API key from database
        api_key = get_api_key_for_tradingview(strategy.user_id)
        if not api_key:
            logger.error(f"No API key found for user {strategy.user_id}")
            return jsonify({"status": "error", "error": "No API key found"}), 401

        # Fork (Trade D781): a resent entry alert that asks for it runs once. Exits are
        # never held back: SELL and COVER only flatten.
        if is_entry_order:
            dedupe_key = webhook_alert_dedupe.key_of(f"chartink:{strategy.id}", data, request.args)
        refused = webhook_alert_dedupe.claim(dedupe_key)
        if refused:
            body, status = webhook_alert_dedupe.answer(refused)
            return jsonify(body), status

        # Process each symbol
        processed_symbols = []
        exits = []
        for symbol in symbols:
            symbol = symbol.strip()
            if not symbol:
                continue

            mapping = mapping_dict.get(symbol)
            if not mapping:
                logger.warning(f"No mapping found for symbol {symbol} in strategy {strategy.id}")
                continue

            # SELL and COVER close only what the strategy itself opened (Trade D941)
            if use_smart_order:
                exits.append(mapping.chartink_symbol)
                processed_symbols.append(symbol)
                continue

            # For BUY and SHORT, use regular order with configured quantity
            payload = {
                "apikey": api_key,
                "strategy": strategy.name,
                "symbol": mapping.chartink_symbol,
                "exchange": mapping.exchange,
                "action": action,
                "product": mapping.product_type,
                "pricetype": "MARKET",
                "quantity": str(mapping.quantity),
            }

            logger.info(
                "Queueing placeorder symbol=%s exchange=%s action=%s qty=%s",
                payload["symbol"],
                payload["exchange"],
                payload["action"],
                payload["quantity"],
            )

            # Queue the order instead of executing directly
            queue_order("placeorder", payload)
            processed_symbols.append(symbol)

        if exits:
            exit_alert = "SELL" if "SELL" in scan_name else "COVER"
            logger.info("Queueing %s exit for strategy %s: %s", exit_alert, strategy.id, exits)
            queue_order(
                "close_own", {"strategy_id": strategy.id, "alert": exit_alert, "symbols": exits}
            )

        webhook_alert_dedupe.finish(dedupe_key, bool(processed_symbols))

        if processed_symbols:
            return jsonify(
                {
                    "status": "success",
                    "message": f"Orders queued for symbols: {', '.join(processed_symbols)}",
                }
            )
        else:
            return jsonify({"status": "warning", "message": "No orders were queued"})

    except Exception as e:
        logger.exception(f"Error processing webhook: {str(e)}")
        webhook_alert_dedupe.finish(dedupe_key, False)
        return jsonify({"status": "error", "error": str(e)}), 500
