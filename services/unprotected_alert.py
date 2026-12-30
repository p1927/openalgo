"""Trade D981 and its script extension: the one "Needs you" alert for a stop or exit that did not go out, and for a
strategy that died holding a position. Alerting only: nothing here sends or changes an order.

A /python strategy, the strategy kit, an example, an SDK script and an OpenScript run all reach
the order API, so the reply is judged there (``alert_unprotected_reply``) and no script has to
change. Flow calls the services directly and marks its own failures, then uses ``tell_once``.
A queued order already pings "waits for your approval" (order_router_service).

Trade D995: the same alert for what the reply cannot show. An accepted order is read back from the
order book (``watch_reply``/``sweep``) until it ends, a failed cancel is checked for an order still
resting (``judge_cancel``), and a script's own log says when a request never reached this server
(``scan_log``).
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from flask import request

from database.auth_db import get_api_key_for_tradingview, get_auth_token_broker, verify_api_key
from database.settings_db import analyze_mode_pinned, get_analyze_mode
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


#: A failed one of these can leave an order resting that was meant to be gone.
_CANCEL_PATHS = frozenset({"cancelorder", "cancelallorder", "cancelgttorder"})

#: How long a market or triggered stop order may stay unfilled, and how often the book is read.
STUCK_SECONDS = 60
_SWEEP_SECONDS = 15
_UNREAD_TRIES = 5
_MAX_WATCHED = 1000
_now = time.monotonic

#: order id (or ("close", key, strategy)) -> what to judge it by. In memory: a restart forgets it.
_watched: dict = {}
_watched_lock = threading.Lock()
_sweeper: threading.Thread | None = None

#: What a script prints when a request of its own got no answer from this server.
UNSENT = "NEEDS-YOU[exit-unsent]"
#: log path -> bytes already read
_log_offsets: dict[str, int] = {}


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


def _orders(api_key: str) -> list[dict[str, Any]]:
    """The order book of the venue the key's orders go to. Raises when it cannot be read."""
    from services.orderbook_service import get_orderbook

    success, reply, _ = get_orderbook(api_key=api_key)
    if not success or reply.get("status") != "success":
        raise ValueError(reply.get("message") or "The order book could not be read")
    data = reply.get("data") or {}
    return list(data.get("orders") or [] if isinstance(data, dict) else data)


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


def _order_words(row: dict, leg: dict) -> str:
    named = {**leg, **{k: v for k, v in row.items() if v not in (None, "")}}
    return " ".join(
        str(named[k]) for k in ("action", "quantity", "symbol") if named.get(k) not in (None, "")
    )


def _resting(row: dict) -> bool:
    return str(row.get("order_status") or "").lower() in ("open", "trigger pending")


# --- accepted, then rejected or left unfilled ---


def _accepted(body: dict, reply: dict) -> list[tuple[str, dict]]:
    """(order id, the leg asked) for each order of the request that the reply says was taken."""
    asked = [leg for leg in body.get("orders") or body.get("legs") or [] if isinstance(leg, dict)]
    rows = reply.get("results") or reply.get("split_results")
    if not isinstance(rows, list):
        return [(str(reply["orderid"]), body)] if reply.get("orderid") else []
    taken = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        symbol = _text(row.get("symbol"))
        leg = next((one for one in asked if symbol and _text(one.get("symbol")) == symbol), None)
        number = row.get("leg", index + 1)
        if leg is None and body.get("legs") and isinstance(number, int):
            leg = asked[number - 1] if 0 < number <= len(asked) else None
        named = {k: row[k] for k in ("symbol", "action") if row.get(k)}
        for part in row.get("split_results") or [row]:
            if part.get("orderid"):
                taken.append((str(part["orderid"]), {**body, **(leg or {}), **named}))
    return taken


def _open_sides(api_key: str) -> set[tuple]:
    return {
        (row.get("symbol"), row.get("exchange"), row.get("product"), float(row["quantity"]) > 0)
        for row in _book(api_key)
        if float(row.get("quantity") or 0)
    }


def watch_reply(path: str, body: dict, reply: Any) -> None:
    """Remember the orders this reply accepted, to read them back until they end."""
    try:
        api_key = body.get("apikey")
        if queued_id(reply) or not isinstance(reply, dict) or not api_key:
            return
        username = verify_api_key(api_key)
        if not username:
            return
        entry = {
            "api_key": api_key,
            "username": username,
            "strategy": str(body.get("strategy") or "An API order"),
            "path": path,
            "analyze": get_analyze_mode(),
            "day": _day_key()[0],
            "due": _now() + STUCK_SECONDS,
            "unread": 0,
            "open_seen": False,
        }
        new = {}
        if path == "closeposition":
            if reply.get("status") != "success":
                return
            # Close All names no order, so what it left open now is checked again later.
            held = _open_sides(api_key)
            if held:
                new[("close", api_key, entry["strategy"])] = {**entry, "held": held}
        else:
            for orderid, leg in _accepted(body, reply):
                new[orderid] = {**entry, "leg": leg}
        if not new:
            return
        with _watched_lock:
            _watched.update(new)
            while len(_watched) > _MAX_WATCHED:
                del _watched[next(iter(_watched))]
        _start_sweeper()
    except Exception:
        logger.exception("Could not watch an accepted %s", path)


def _tell_order(entry: dict, row: dict, fate: str) -> None:
    """Alert, when the order would have reduced a position."""
    leg = entry["leg"]
    words = _exit_words(entry["path"], leg, entry["api_key"])
    if words is None:
        return
    tell_once(
        (entry["username"], "after", entry["strategy"], _text(leg.get("symbol")), fate),
        entry["username"],
        entry["strategy"],
        "A stop or exit order did not fill",
        f"{_order_words(row, leg) or 'An order'} was accepted and {fate}.{words}",
    )


def _judge_close(entry: dict) -> None:
    left = sorted({str(side[0]) for side in _open_sides(entry["api_key"]) & entry["held"]})
    if left:
        tell_once(
            (entry["username"], "close left", entry["strategy"]),
            entry["username"],
            entry["strategy"],
            "Close all left positions open",
            f"Still open after Close all was accepted: {', '.join(left[:10])}. "
            "Check the order book and positions.",
        )


def _judge_watched(entry: dict, row: dict | None) -> bool:
    """True when this order needs no further reading."""
    if row is None:
        entry["unread"] += 1
        if entry["unread"] < _UNREAD_TRIES:
            return False
        if _text(entry["leg"].get("pricetype") or "MARKET") != "LIMIT":
            _tell_order(entry, {}, "its fill could not be confirmed; check the order book")
        return True
    status = str(row.get("order_status") or "").lower()
    pricetype = _text(row.get("pricetype") or entry["leg"].get("pricetype") or "MARKET")
    if status == "rejected":
        why = row.get("rejection_reason") or "no reason given"
        _tell_order(entry, row, f"then rejected: {why}")
        return True
    if status == "complete" or (status == "cancelled" and pricetype != "MARKET"):
        return True
    if status == "cancelled":
        _tell_order(entry, row, "then cancelled unfilled")
        return True
    if status != "open" or pricetype == "LIMIT":  # resting, as it was meant to
        return False
    if pricetype in ("SL", "SL-M") and not entry["open_seen"]:
        entry["open_seen"] = True  # triggered: it gets the same age as a market order
        return False
    _tell_order(entry, row, "is still not filled; check the order book")
    return True


def sweep() -> None:
    """Read back each watched order that is due. Sends and changes no order."""
    today, now = _day_key()[0], _now()
    with _watched_lock:
        due = [(key, e) for key, e in _watched.items() if e["due"] <= now or e["day"] != today]
    books: dict = {}
    for key, entry in due:
        done = entry["day"] != today
        try:
            if not done:
                with analyze_mode_pinned(entry["analyze"]):
                    if entry["path"] == "closeposition":
                        _judge_close(entry)
                        done = True
                    else:
                        venue = (entry["api_key"], entry["analyze"])
                        if venue not in books:
                            try:
                                books[venue] = {
                                    str(row.get("orderid")): row
                                    for row in _orders(entry["api_key"])
                                }
                            except Exception:
                                logger.warning("The order book could not be read", exc_info=True)
                                books[venue] = {}
                        done = _judge_watched(entry, books[venue].get(key))
        except Exception:
            logger.exception("Could not read back an accepted order")
            entry["unread"] += 1
            done = entry["unread"] >= _UNREAD_TRIES
        with _watched_lock:
            if done:
                _watched.pop(key, None)
            else:
                entry["due"] = now + STUCK_SECONDS


def _sweep_forever() -> None:
    while True:
        time.sleep(_SWEEP_SECONDS)
        if _watched:
            _worker.submit(releases_scoped_sessions(sweep)).result()


def _start_sweeper() -> None:
    global _sweeper
    if _sweeper is None or not _sweeper.is_alive():
        _sweeper = threading.Thread(target=_sweep_forever, daemon=True, name="order-read-back")
        _sweeper.start()


# --- failed cancel ---


def judge_cancel(path: str, body: dict, reply: Any, status: int | None = None) -> None:
    """Alert when a cancel that did not fully work may have left an order resting."""
    try:
        reply = reply if isinstance(reply, dict) else {}
        failed = reply.get("failed_cancellations") or []
        if reply.get("status") == "success" and not failed:
            return
        api_key = body.get("apikey")
        username = verify_api_key(api_key) if api_key else None
        if not username:
            return
        strategy = str(body.get("strategy") or "An API order")
        said = str(reply.get("message") or f"HTTP {status}")

        def tell(what: str, text: str) -> None:
            tell_once(
                (username, path, strategy, what, said),
                username,
                strategy,
                "An order could not be cancelled",
                text,
            )

        if path == "cancelgttorder":
            trigger = body.get("trigger_id")
            if status != 404:
                tell(str(trigger), f"GTT {trigger} was not cancelled and may still fire: {said}.")
            return
        orderid = str(body.get("orderid") or "") if path == "cancelorder" else ""
        try:
            resting = [row for row in _orders(api_key) if _resting(row)]
        except Exception:
            logger.warning("The order book could not be read after a failed cancel", exc_info=True)
            named = f"Order {orderid}" if orderid else "Orders"
            tell(orderid, f"Cancel failed: {said}. {named} may still be resting and can fill.")
            return
        named = {str(one.get("orderid") if isinstance(one, dict) else one) for one in failed}
        if orderid:
            named = {orderid}
        resting = [row for row in resting if not named or str(row.get("orderid")) in named]
        if resting:
            left = "; ".join(
                f"order {row.get('orderid')} ({_order_words(row, {})})" for row in resting[:10]
            )
            tell(orderid, f"Cancel failed: {said}. Still resting and can still fill: {left}.")
    except Exception:
        logger.exception("Could not alert the trader about a failed %s", path)


# --- a request that never reached this server ---


def scan_log(username: str | None, name: str, path: Path | str) -> None:
    """Alert for each new line of a script's log saying a request got no answer from us."""
    try:
        path = Path(path)
        if not username or not path.is_file():
            return
        start = _log_offsets.get(str(path), 0)
        with path.open("rb") as handle:
            handle.seek(start)
            chunk = handle.read()
        whole = chunk[: chunk.rfind(b"\n") + 1]  # a line still being written waits
        _log_offsets[str(path)] = start + len(whole)
        for line in whole.decode("utf-8", errors="replace").splitlines():
            _, marker, said = line.partition(UNSENT)
            if not marker:
                continue
            said = said.strip()[:300]
            tell_once(
                (username, "unsent", name, said.partition(":")[0]),
                username,
                name,
                "A stop or exit may not have reached OpenAlgo",
                f"{name} got no answer for an exit. {said} Check positions and the order book.",
            )
    except Exception:
        logger.exception("Could not read the log of %s", name)


# --- OpenScript Stop ---


def close_failed(user_id: str | None, name: str, why: str, log_file: str) -> None:
    """A Stop that asked a run to close did not; the page may not be open to show it."""
    if not user_id:
        return
    last = ""
    try:
        with open(log_file, "rb") as handle:
            handle.seek(max(0, handle.seek(0, 2) - 2000))
            lines = handle.read().decode("utf-8", errors="replace").strip().splitlines()
        last = f" Its log says: {lines[-1].strip()[:500]}" if lines else ""
    except OSError:
        logger.debug("No log to quote for %s", name)
    tell_once(
        (user_id, "stop close", name, why),
        user_id,
        name,
        "A strategy Stop did not close its position",
        f"{name}: {why}{last}",
    )


def alert_unprotected_reply(response):
    """``after_request`` of the order API. The reply goes out unchanged."""
    try:
        path = request.path.rstrip("/").rsplit("/", 1)[-1]
        if path in _ORDER_PATHS or path in _CANCEL_PATHS:
            body = request.get_json(silent=True)
            reply = response.get_json(silent=True)
            done = isinstance(reply, dict) and reply.get("status") == "success"
            if not isinstance(body, dict):
                pass
            elif path in _CANCEL_PATHS:
                if not done or reply.get("failed_cancellations"):
                    _later(judge_cancel, path, body, reply, response.status_code)
            else:
                if not (done and not _not_done(body, reply)):
                    _later(judge_reply, path, body, reply, response.status_code)
                # A GTT rests until it fires; its id is no order id.
                if path != "placegttorder" and isinstance(reply, dict):
                    _later(watch_reply, path, body, reply)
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
