import copy
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Dict, Optional, Tuple

from database.analyzer_db import AnalyzerLog, db_session
from database.apilog_db import async_log_order
from database.apilog_db import executor as log_executor
from database.auth_db import get_auth_token_broker
from database.settings_db import get_analyze_mode, read_analyze_mode, set_analyze_mode
from database.strategy_module_db import has_open_run
from events.agent_events import NeedsYouEvent
from utils.event_bus import bus
from utils.keyed_locks import LockBusy
from utils.logging import get_logger

# Initialize logger
logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Changing the analyzer (sandbox) mode as one step
# ---------------------------------------------------------------------------

#: Held across writing the mode and bringing the sandbox execution engine and
#: square-off scheduler in line with it. The three places that change the
#: mode used to do the two separately, so a double click or two devices could
#: interleave them: one request set Sandbox, the other set Live and stopped an
#: engine that was not running yet, then the first started it, leaving Live
#: mode with the sandbox engine running (or Sandbox mode with the engine and
#: square-off stopped, so sandbox SL and LIMIT orders never triggered). A
#: stdlib lock, green under eventlet, because its holder does database work and
#: joins the engine thread. A real OS thread under eventlet (the Telegram bot)
#: reaches it through utils.real_threading.run_on_hub.
_MODE_LOCK = threading.Lock()

#: How long a mode change waits for one already in progress, under the gthread
#: worker only. Elsewhere it waits as long as it takes, as the steps it now
#: queues behind always did.
MODE_TRANSITION_TIMEOUT_SECONDS = 30.0

MODE_BUSY_MESSAGE = "Another mode change is still in progress. Try again in a moment."

ANALYZER_TOGGLE_SEMI_AUTO_MESSAGE = (
    "Analyzer mode cannot be switched through the API while Semi-Auto mode is on. "
    "Switch it yourself from the top bar in OpenAlgo."
)
ANALYZER_TOGGLE_UNREADABLE_MESSAGE = (
    "OpenAlgo could not read whether this account needs your approval for orders, "
    "so analyzer mode was not changed. Try again in a moment."
)


@contextmanager
def mode_transition(timeout: float | None = MODE_TRANSITION_TIMEOUT_SECONDS) -> Iterator[None]:
    """Hold the analyzer-mode lock for a change that must not interleave with another.

    For a mode change and for anything that must not run beside one (a
    sandbox reset, say).

    Args:
        timeout: Seconds to wait for a change already in progress. Applied
            only under the gthread worker; elsewhere the wait is unbounded.

    Raises:
        LockBusy: Under gthread, when another change held the lock for longer
            than ``timeout``. Its message is ``MODE_BUSY_MESSAGE``.
    """
    from utils.runtime import gthread_active

    wait = timeout if (timeout is not None and gthread_active()) else None
    acquired = _MODE_LOCK.acquire() if wait is None else _MODE_LOCK.acquire(timeout=wait)
    if not acquired:
        raise LockBusy("analyze_mode", name="analyzer-mode", timeout=wait)
    try:
        yield
    finally:
        _MODE_LOCK.release()


def paper_still_trades() -> bool:
    """Whether paper has something running without the switch, so the sandbox must run on a live
    platform too: a paper agent bot, an open sandbox strategy run, or a paper position, resting
    order or GTT. An unreadable book keeps the sandbox running, which only ever touches paper.
    """
    from database.agent_db import any_paper_bot
    from database.sandbox_db import open_paper_book

    if any_paper_bot():
        return True
    try:
        held, resting = open_paper_book()
    except Exception:
        logger.exception("The paper book could not be read; the sandbox keeps running")
        return True
    return bool(held or resting) or has_open_run("sandbox") is not False


def run_sandbox_for_run(mode: str) -> None:
    """Start the sandbox for a sandbox strategy run opened while the platform is in Live mode."""
    if mode != "sandbox" or read_analyze_mode() is not False:
        return
    from services.agent.bots import run_the_sandbox

    run_the_sandbox()


def _reconcile_sandbox(mode: bool, *, with_scheduler: bool, catchup: bool) -> None:
    """Start or stop the sandbox machinery so it matches ``mode``.

    Args:
        mode: The persisted analyzer mode.
        with_scheduler: Also start or stop the square-off scheduler.
        catchup: When turning on, run the missed-settlement catch-up.
    """
    from sandbox.execution_thread import start_execution_engine, stop_execution_engine
    from sandbox.squareoff_thread import start_squareoff_scheduler, stop_squareoff_scheduler

    if mode:
        success, message = start_execution_engine()
        if not success:
            logger.warning(f"Failed to start execution engine: {message}")
        if with_scheduler:
            start_squareoff_scheduler()

        if catchup:
            # Run catch-up settlement for any missed settlements while app was stopped
            from sandbox.position_manager import catchup_missed_settlements

            try:
                catchup_missed_settlements()
                logger.info("Catch-up settlement check completed")
            except Exception as e:
                logger.exception(f"Error in catch-up settlement: {e}")

        if with_scheduler:
            logger.info("Analyzer mode enabled - Execution engine and square-off scheduler started")
        elif success:
            logger.info("Execution engine started for Analyze mode")
    else:
        if paper_still_trades():
            logger.info("Analyzer mode disabled - the sandbox keeps running for open paper trading")
            return
        success, message = stop_execution_engine()
        if not success:
            logger.warning(f"Failed to stop execution engine: {message}")
        if with_scheduler:
            stop_squareoff_scheduler()
            logger.info(
                "Analyzer mode disabled - Execution engine and square-off scheduler stopped"
            )
        elif success:
            logger.info("Execution engine stopped for Live mode")


def _live_account() -> tuple[str, str | None, str | None]:
    """``(username, auth_token, broker)`` of the account's Live session."""
    from database.auth_db import get_api_key_for_tradingview
    from database.user_db import find_user_by_username

    user = find_user_by_username()
    if not user:
        return "", None, None
    api_key = get_api_key_for_tradingview(user.username)
    token, broker = get_auth_token_broker(api_key) if api_key else (None, None)
    return user.username, token, broker


def _tell_left_behind(username: str, subject: str, text: str) -> str:
    """Send a left-behind warning to the "Needs you" alert channels, and give it back."""
    try:
        bus.publish(
            NeedsYouEvent(
                username=username,
                bot="OpenAlgo",
                kind="engine",
                origin="engine",
                subject=subject,
                text=text,
            )
        )
    except Exception:
        logger.exception("The alert channels were not told: %s", subject)
    return text


def _named(symbols: list[str]) -> str:
    more = f" and {len(symbols) - 5} more" if len(symbols) > 5 else ""
    return ", ".join(symbols[:5]) + more


def warn_left_behind(was_analyze: bool | None, analyze: bool) -> str | None:
    """What a switch leaves behind in the other book, or None. ``was_analyze`` None: the mode
    before could not be read, so it warns rather than stay silent."""
    if analyze and was_analyze is not True:
        return warn_live_left_behind()
    if not analyze and was_analyze is not False:
        return warn_paper_left_behind()
    return None


def warn_paper_left_behind() -> str | None:
    """Say what stays open in the paper account after a switch from Analyze to Live.

    Returns the warning, also sent to the "Needs you" alert channels, or None when the
    paper book was read and is flat. It never blocks or reroutes anything.
    """
    from database.sandbox_db import open_paper_book
    from database.user_db import find_user_by_username

    try:
        held, resting = open_paper_book()
    except Exception:
        logger.exception("The paper book could not be read after the switch to Live")
        found = "Your paper positions could not be read, so some may still be open."
    else:
        if not held and not resting:
            return None
        found = " ".join(
            f"Your paper account still has {what}: {_named(symbols)}."
            for what, symbols in (("open positions", held), ("waiting orders", resting))
            if symbols
        )
    try:
        user = find_user_by_username()
    except Exception:
        logger.exception("Could not read the user to tell about the paper positions")
        user = None
    text = (
        f"OpenAlgo is now in Live mode. {found} New exits from signals, scripts and this app "
        "now go to your Live account: they do not close paper positions and can open real "
        "ones. Switch back to Analyze to close them."
    )
    return _tell_left_behind(user.username if user else "", "Paper positions left open in Live mode", text)


def warn_live_left_behind() -> str | None:
    """Say what stays open in the Live account after a switch from Live to Analyze.

    Returns the warning, also sent to the "Needs you" alert channels, or None when the
    Live position book was read and is flat. It never blocks or reroutes anything.
    """
    username = ""
    rows, problem = [], "no broker session"
    try:
        from services.scalping_exit import read_positions_in_time

        username, token, broker = _live_account()
        if token and broker:
            rows, problem = read_positions_in_time((None, token, broker))
        held = [str(row.get("symbol")) for row in rows if float(row.get("quantity") or 0)]
    except Exception:
        logger.exception("The Live positions could not be read after the switch to Analyze")
        held, problem = [], "the read failed"
    if held:
        found = f"Your Live account still has open positions: {_named(held)}."
    elif problem:
        found = "Your Live positions could not be read, so some may still be open."
    else:
        return None
    text = (
        f"OpenAlgo is now in Analyze mode. {found} New exits from signals, scripts and this "
        "app now trade on paper only and will not close them. Switch back to Live, or close "
        "them at your broker."
    )
    return _tell_left_behind(username, "Live positions left open in Analyze mode", text)


def was_analyze_mode() -> bool | None:
    """The mode before a switch; None when it cannot be read, so the switch warns."""
    try:
        return bool(get_analyze_mode())
    except Exception:
        logger.exception("The mode before the switch could not be read")
        return None


def tell_screens(analyze: bool) -> None:
    """Trade: have every open screen read the mode again, whoever switched it (web, REST, chat)."""
    try:
        from extensions import emit_from_any_thread

        emit_from_any_thread("app_mode_changed", {"analyze_mode": analyze})
    except Exception:
        logger.exception("Could not tell the open screens about the mode")


def apply_analyze_mode(
    new_mode: bool | None = None,
    *,
    toggle: bool = False,
    with_scheduler: bool = True,
    catchup: bool = True,
    timeout: float | None = MODE_TRANSITION_TIMEOUT_SECONDS,
    warnings: list[str] | None = None,
) -> bool:
    """Set the analyzer mode and bring the sandbox engine in line with it, as one step.

    The engine is reconciled to the mode that was actually persisted, read
    back after the write, and it is reconciled even when the write raised, so
    the mode and the engine cannot be left disagreeing. When nothing races,
    the steps and their outcome are exactly what each caller did before.

    Args:
        new_mode: The mode to set. Ignored when ``toggle`` is True.
        toggle: Flip the current mode instead, read under the lock.
        with_scheduler: Also start or stop the square-off scheduler.
        catchup: When turning on, run the missed-settlement catch-up.
        timeout: See :func:`mode_transition`.
        warnings: Gets the :func:`warn_left_behind` text of the switch.

    Returns:
        The persisted mode: True for analyzer (sandbox) mode.

    Raises:
        LockBusy: Under gthread, another change is still in progress.
        Exception: Whatever writing the mode raised, after the reconcile.
    """
    with mode_transition(timeout):
        was_analyze = was_analyze_mode()
        if toggle:
            new_mode = not get_analyze_mode()
        try:
            set_analyze_mode(bool(new_mode))
        finally:
            persisted = bool(get_analyze_mode())
            _reconcile_sandbox(persisted, with_scheduler=with_scheduler, catchup=catchup)
            tell_screens(persisted)  # also after a failed write: they show what is stored
    # Outside the lock: a slow broker must not hold up the next switch.
    if warning := warn_left_behind(was_analyze, persisted):
        if warnings is not None:
            warnings.append(warning)
    return persisted


def get_analyzer_status_with_auth(
    analyzer_data: dict[str, Any], auth_token: str, broker: str, original_data: dict[str, Any]
) -> tuple[bool, dict[str, Any], int]:
    """
    Get analyzer mode status and statistics.

    Args:
        analyzer_data: Analyzer data (currently just apikey)
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    request_data = copy.deepcopy(original_data)
    if "apikey" in request_data:
        request_data.pop("apikey", None)

    try:
        # Get current analyzer mode
        current_mode = get_analyze_mode()

        # Get analyzer logs count
        logs_count = db_session.query(AnalyzerLog).count()

        response_data = {
            "status": "success",
            "data": {
                "mode": "analyze" if current_mode else "live",
                "analyze_mode": current_mode,
                "total_logs": logs_count,
                # A live strategy-module run sends real orders whatever the toggle says.
                # None = unreadable, never "no".
                "live_strategy_running": has_open_run("live"),
            },
        }

        log_executor.submit(async_log_order, "analyzer_status", request_data, response_data)
        return True, response_data, 200

    except Exception as e:
        logger.exception(f"Error getting analyzer status: {e}")
        error_response = {"status": "error", "message": str(e)}
        log_executor.submit(async_log_order, "analyzer_status", original_data, error_response)
        return False, error_response, 500


def toggle_analyzer_mode_with_auth(
    analyzer_data: dict[str, Any], auth_token: str, broker: str, original_data: dict[str, Any]
) -> tuple[bool, dict[str, Any], int]:
    """
    Toggle analyzer mode on/off.

    Args:
        analyzer_data: Analyzer data containing mode
        auth_token: Authentication token for the broker API
        broker: Name of the broker
        original_data: Original request data for logging

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    request_data = copy.deepcopy(original_data)
    if "apikey" in request_data:
        request_data.pop("apikey", None)

    try:
        # Get the requested mode
        new_mode = analyzer_data.get("mode", False)

        # Set the analyzer mode and start or stop the execution engine and
        # square-off scheduler to match, as one step.
        warnings: list[str] = []
        try:
            new_mode = apply_analyze_mode(new_mode, warnings=warnings)
        except LockBusy:
            busy_response = {"status": "error", "message": MODE_BUSY_MESSAGE}
            log_executor.submit(async_log_order, "analyzer_toggle", original_data, busy_response)
            return False, busy_response, 409

        # Get logs count for response
        logs_count = db_session.query(AnalyzerLog).count()

        response_data = {
            "status": "success",
            "data": {
                "mode": "analyze" if new_mode else "live",
                "analyze_mode": new_mode,
                "total_logs": logs_count,
                "message": f"Analyzer mode switched to {'analyze' if new_mode else 'live'}",
            },
        }
        if warnings:
            response_data["data"]["warning"] = warnings[0]

        log_executor.submit(async_log_order, "analyzer_toggle", request_data, response_data)
        return True, response_data, 200

    except Exception as e:
        logger.exception(f"Error toggling analyzer mode: {e}")
        error_response = {"status": "error", "message": str(e)}
        log_executor.submit(async_log_order, "analyzer_toggle", original_data, error_response)
        return False, error_response, 500


def get_analyzer_status(
    analyzer_data: dict[str, Any],
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Get analyzer mode status and statistics.
    Supports both API-based authentication and direct internal calls.

    Args:
        analyzer_data: Analyzer data (currently just apikey)
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    original_data = copy.deepcopy(analyzer_data)
    if api_key:
        original_data["apikey"] = api_key

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        # Add API key to analyzer data
        analyzer_data["apikey"] = api_key

        AUTH_TOKEN, broker_name = get_auth_token_broker(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        return get_analyzer_status_with_auth(analyzer_data, AUTH_TOKEN, broker_name, original_data)

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return get_analyzer_status_with_auth(analyzer_data, auth_token, broker, original_data)

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400


def toggle_analyzer_mode(
    analyzer_data: dict[str, Any],
    api_key: str | None = None,
    auth_token: str | None = None,
    broker: str | None = None,
) -> tuple[bool, dict[str, Any], int]:
    """
    Toggle analyzer mode on/off.
    Supports both API-based authentication and direct internal calls.

    Args:
        analyzer_data: Analyzer data containing mode
        api_key: OpenAlgo API key (for API-based calls)
        auth_token: Direct broker authentication token (for internal calls)
        broker: Direct broker name (for internal calls)

    Returns:
        Tuple containing:
        - Success status (bool)
        - Response data (dict)
        - HTTP status code (int)
    """
    original_data = copy.deepcopy(analyzer_data)
    if api_key:
        original_data["apikey"] = api_key

    # Case 1: API-based authentication
    if api_key and not (auth_token and broker):
        # Add API key to analyzer data
        analyzer_data["apikey"] = api_key

        AUTH_TOKEN, broker_name = get_auth_token_broker(api_key)
        if AUTH_TOKEN is None:
            error_response = {"status": "error", "message": "Invalid openalgo apikey"}
            # Skip logging for invalid API keys to prevent database flooding
            return False, error_response, 403

        # SEBI Research Analyst compliance: in Semi-Auto mode switching between
        # Live and analyzer mode is the client's decision alone, made in the UI.
        from services.order_router_service import refuse_unless_auto

        def log_refusal(error_response: dict[str, Any]) -> None:
            log_executor.submit(async_log_order, "analyzer_toggle", original_data, error_response)

        refused = refuse_unless_auto(
            api_key,
            "analyzer_toggle",
            ANALYZER_TOGGLE_SEMI_AUTO_MESSAGE,
            log_refusal,
            unreadable_message=ANALYZER_TOGGLE_UNREADABLE_MESSAGE,
        )
        if refused is not None:
            return refused

        # An API key may only make the platform safer. Going live needs the confirmed switch in the UI.
        if not analyzer_data.get("mode"):
            error_response = {
                "status": "error",
                "message": "Switching to live is not allowed over the API. Confirm it in the OpenAlgo UI.",
            }
            log_executor.submit(async_log_order, "analyzer_toggle", original_data, error_response)
            return False, error_response, 403

        return toggle_analyzer_mode_with_auth(analyzer_data, AUTH_TOKEN, broker_name, original_data)

    # Case 2: Direct internal call with auth_token and broker
    elif auth_token and broker:
        return toggle_analyzer_mode_with_auth(analyzer_data, auth_token, broker, original_data)

    # Case 3: Invalid parameters
    else:
        error_response = {
            "status": "error",
            "message": "Either api_key or both auth_token and broker must be provided",
        }
        return False, error_response, 400
