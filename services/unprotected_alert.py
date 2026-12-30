"""Trade D981 and its script extension: the one "Needs you" alert for a stop or exit that did not go out, and for a
strategy that died holding a position. Alerting only: nothing here sends or changes an order.

A /python strategy, the strategy kit, an example, an SDK script and an OpenScript run all reach
the order API, so the reply is judged there (``alert_unprotected_reply``) and no script has to
change. Flow calls the services directly and marks its own failures, then uses ``tell_once``.
A queued order already pings "waits for your approval" (order_router_service).
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from flask import request

from database.auth_db import get_api_key_for_tradingview, get_auth_token_broker, verify_api_key
from database.settings_db import get_analyze_mode
from events.agent_events import NeedsYouEvent
from services.reduce_only_service import _positions
from utils.db_sessions import releases_scoped_sessions
from utils.event_bus import bus
from utils.logging import get_logger
from utils.order_reply import may_be_placed, queued_id

logger = get_logger(__name__)

#: (IST day, what) already said. A restart forgets it, so it is said once more.
_told: set[tuple] = set()

#: The order API paths that can carry an exit or a stop.
_ORDER_PATHS = frozenset(
    {
        "placeorder",
        "placesmartorder",
        "splitorder",
        "basketorder",
        "optionsorder",
        "optionsmultiorder",
        "closeposition",
        "modifyorder",
        "placegttorder",
    }
)

# ponytail: one worker, so a burst of failures queues behind its position reads.
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="unprotected-alert")


def _later(job, *args) -> None:
    """Run off the request: a script must not wait on our position read for its reply."""
    _worker.submit(releases_scoped_sessions(job), *args)


def _day_key(*what) -> tuple:
    return (datetime.now(ZoneInfo("Asia/Kolkata")).date(), *what)


def tell_once(what: tuple, username: str, bot: str, subject: str, said: str) -> None:
    """One Needs you ping per IST day for the same ``what``."""
    from services.agent.outbound import redacted

    key = _day_key(*what)
    if key in _told:
        return
    bus.publish(
        NeedsYouEvent(
            username=username,
            bot=bot,
            kind="failed",
            origin="engine",
            subject=subject,
            text=redacted(said),
        )
    )
    _told.add(key)


def _book(api_key: str) -> list[dict[str, Any]]:
    """The position book of the venue the key's orders go to. Raises when it cannot be read."""
    auth_token, broker = get_auth_token_broker(api_key)
    return _positions(api_key, auth_token or "", broker or "", get_analyze_mode())


def _text(value: Any) -> str:
    return str(value or "").strip().upper()


def _quantities(rows: list[dict[str, Any]], leg: dict[str, Any]) -> list[float]:
    """The open quantities an order for ``leg`` would act on."""
    symbol, product = _text(leg.get("symbol")), _text(leg.get("product"))
    underlying, side = _text(leg.get("underlying")), _text(leg.get("option_type"))
    held = []
    for row in rows:
        name = _text(row.get("symbol"))
        if symbol:
            if name != symbol:
                continue
        # An option leg refused before its contract was chosen: any held one of that side.
        elif not (underlying and side and name.startswith(underlying) and name.endswith(side)):
            continue
        if product and _text(row.get("product")) != product:
            continue
        held.append(float(row.get("quantity") or 0))
    return held


def _exit_words(path: str, leg: dict[str, Any], api_key: str) -> str | None:
    """None for an order that reduces nothing, else what to add to the alert."""
    action = _text(leg.get("action"))
    if path == "closeposition" or leg.get("stop_loss_exit") or leg.get("reduce_only"):
        return ""
    # A delivery sale only sells what is held, often as holdings that no position shows.
    if action == "SELL" and _text(leg.get("product")) == "CNC":
        return ""
    try:
        held = _quantities(_book(api_key), leg)
        if path == "placesmartorder":
            target = float(leg.get("position_size"))
            reduces = any(q and (abs(target) < abs(q) or target * q < 0) for q in held)
        else:
            reduces = any((q > 0 and action == "SELL") or (q < 0 and action == "BUY") for q in held)
    except Exception:
        logger.warning("Positions could not be read to judge a failed order", exc_info=True)
        return " Positions could not be read, so this may be an exit."
    return "" if reduces else None


def _failed(row: dict[str, Any]) -> bool:
    return (
        row.get("status") != "success"
        or bool(row.get("outcome_unknown"))
        or any(_failed(part) for part in row.get("split_results") or [])
    )


def _not_done(body: dict, reply: Any) -> list[tuple[dict, Any]]:
    """(the order asked, its failed answer) for each order of the request that did not go out."""
    if queued_id(reply):
        return []
    rows = None
    if isinstance(reply, dict):
        rows = reply.get("results") or reply.get("split_results")
    if not isinstance(rows, list):
        if isinstance(reply, dict) and reply.get("status") == "success":
            return []
        asked = body.get("orders") or body.get("legs") or [{}]
        return [({**body, **leg}, reply) for leg in asked if isinstance(leg, dict)]
    asked = [leg for leg in body.get("orders") or body.get("legs") or [] if isinstance(leg, dict)]
    failed = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not _failed(row):
            continue
        # A basket is answered out of order, so its rows are found by symbol; option legs by
        # their number.
        symbol = _text(row.get("symbol"))
        leg = next((one for one in asked if symbol and _text(one.get("symbol")) == symbol), None)
        if leg is None and body.get("legs"):
            number = row.get("leg", index + 1)
            leg = asked[number - 1] if isinstance(number, int) and 0 < number <= len(asked) else {}
        named = {k: row[k] for k in ("symbol", "action") if row.get(k)}
        failed.append(({**body, **(leg or {}), **named}, row))
    return failed


def judge_reply(path: str, body: dict, reply: Any, status: int) -> None:
    """Alert for each exit or stop in this request that its reply does not confirm."""
    try:
        api_key = body.get("apikey")
        not_done = _not_done(body, reply)
        username = verify_api_key(api_key) if not_done and api_key else None
        if not username:
            return
        strategy = str(body.get("strategy") or "An API order")
        for leg, answer in not_done:
            said = answer.get("message") if isinstance(answer, dict) else None
            said = str(said or f"HTTP {status}")
            symbol = leg.get("symbol") or " ".join(
                str(leg.get(k) or "") for k in ("underlying", "offset", "option_type")
            )
            order = " ".join(
                str(part)
                for part in (leg.get("action"), leg.get("quantity"), symbol.strip())
                if part not in (None, "")
            )
            what = (username, path, strategy, symbol, _text(leg.get("action")), said)
            if _day_key(*what) in _told:
                continue
            words = _exit_words(path, leg, api_key)
            if words is None:
                continue
            fate = (
                "may or may not have been placed; check the order book"
                if may_be_placed(answer, status)
                else "was not placed"
            )
            tell_once(
                what,
                username,
                strategy,
                "A stop or exit order did not go through",
                f"{order or 'Close of all positions'} {fate}: {said}.{words}",
            )
    except Exception:
        logger.exception("Could not alert the trader about a failed %s", path)


def alert_unprotected_reply(response):
    """``after_request`` of the order API. The reply goes out unchanged."""
    try:
        path = request.path.rstrip("/").rsplit("/", 1)[-1]
        if path in _ORDER_PATHS:
            body = request.get_json(silent=True)
            reply = response.get_json(silent=True)
            done = isinstance(reply, dict) and reply.get("status") == "success"
            if isinstance(body, dict) and not (done and not _not_done(body, reply)):
                _later(judge_reply, path, body, reply, response.status_code)
    except Exception:
        logger.exception("Could not look at an order reply for the unprotected-exit alert")
    return response


def _api_key_of(user_id: str) -> str | None:
    return get_api_key_for_tradingview(user_id)


def _judge_death(user_id: str, name: str, how: str) -> None:
    try:
        try:
            rows = _book(_api_key_of(user_id))
            open_now = [
                f"{row.get('symbol')} {row.get('quantity')}"
                for row in rows
                if float(row.get("quantity") or 0)
            ]
            if not open_now:
                return
            held = f"Open positions: {', '.join(open_now[:10])}."
        except Exception:
            logger.warning("Positions could not be read after %s stopped", name, exc_info=True)
            held = "Positions could not be read."
        tell_once(
            (user_id, "died", name, how),
            user_id,
            name,
            "A strategy stopped by itself",
            f"{name} {how}. Its stops and exits no longer run. {held}",
        )
    except Exception:
        logger.exception("Could not alert the trader that %s stopped", name)


def strategy_died(user_id: str | None, name: str, how: str) -> None:
    """A strategy or run ended without being told to. Alerts if a position is open."""
    if user_id:
        _later(_judge_death, user_id, name, how)
