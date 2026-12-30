"""Fork (Trade D763): a broker session that stopped working never reads as an empty account.

Most plugins turn a refused token into ``{}``, zeros or no rows, which a caller
takes as no money, no holdings and no resting orders. One place says so instead:
the funds, holdings, order book and trade book reads are wrapped here, and the
position book's own checks (utils/position_read.py) use the same sentence.
"""

import functools
import json
from collections.abc import Callable
from typing import Any

from utils.httpx_client import watch_for_refused_token, watch_for_unreadable_replies
from utils.position_read import broker_display_name, says_no_positions, session_ended_message
from utils.thread_safe_cache import LockedTTLCache

#: The key that holds the rows in each book's answer; the others are the data itself.
_ROW_KEYS = ("holdings", "orders")

_BOOKS_EMPTY_WORDS = ("no holding",)


def _unread_message(broker: str, book: str) -> str:
    return (
        f"OpenAlgo could not read your {book} from {broker_display_name(broker)}. "
        "If your broker session has expired, log in to it again in OpenAlgo."
    )


def _is_zero(value: Any) -> bool:
    try:
        return float(value) == 0
    except (TypeError, ValueError):
        return not value


def _is_blank(data: Any) -> bool:
    """No rows, or funds with nothing but zeros."""
    if isinstance(data, dict):
        for key in _ROW_KEYS:
            if key in data:
                return not data[key]
        return all(_is_zero(value) for value in data.values())
    return not data


def _says_empty(body: bytes) -> bool:
    """A reply that is the broker's own "you have none", whatever its status."""
    try:
        reply = json.loads(body)
    except ValueError:
        return False
    if says_no_positions(reply, orders=True):
        return True
    text = str(reply).lower()
    return any(words in text for words in _BOOKS_EMPTY_WORDS)


def guard_book_read(book: str) -> Callable:
    """Fail a ``(auth_token, broker, original_data)`` read that only looks empty.

    Rows that did arrive are passed through whatever else was refused. Sandbox
    answers are left alone: they are not the broker's book.
    """

    def decorate(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(auth_token, broker, original_data=None):
            with watch_for_refused_token() as refused, watch_for_unreadable_replies() as bad:
                success, response, status = func(auth_token, broker, original_data)
            if response.get("mode") == "analyze" or status == 429:
                return success, response, status
            data = response.get("data")
            if success and not _is_blank(data):
                return success, response, status
            if refused:
                return False, {"status": "error", "message": session_ended_message(broker)}, 500
            # ``{}`` is every funds plugin's failure answer: a real one names its fields.
            no_funds = success and book == "funds" and not data
            if success and (no_funds or any(not _says_empty(body) for body in bad)):
                return False, {"status": "error", "message": _unread_message(broker, book)}, 500
            return success, response, status

        return wrapper

    return decorate


def _has_figure(value: Any) -> bool:
    """A number other than 0 anywhere in a quote, depth, history or multiquote answer."""
    if isinstance(value, dict):
        return any(_has_figure(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_figure(item) for item in value)
    try:
        return float(value) != 0
    except (TypeError, ValueError):
        return False


def guard_market_read(what: str) -> Callable:
    """The same for quotes, depth and history: ``(auth_token, feed_token, broker, ...)``.

    Several plugins answer a dead token with a price of 0, which a price check or a
    chart reads as the market. An answer with any figure in it is passed through.
    """

    def decorate(func: Callable) -> Callable:
        @functools.wraps(func)
        def wrapper(auth_token, feed_token, broker, *args, **kwargs):
            with watch_for_refused_token() as refused, watch_for_unreadable_replies() as bad:
                success, response, status = func(
                    auth_token, feed_token, broker, *args, **kwargs
                )
            if status in (400, 404, 429):  # a bad request, no such thing, or busy
                return success, response, status
            data = response.get("data", response.get("results"))
            if success and _has_figure(data):
                return success, response, status
            if refused:
                return False, {"status": "error", "message": session_ended_message(broker)}, 500
            if success:
                said = data if isinstance(data, dict) else {}
                failed = said.get("status") == "error" or said.get("error")
                if failed or any(not _says_empty(body) for body in bad):
                    return False, {"status": "error", "message": _unread_message(broker, what)}, 500
            return success, response, status

        return wrapper

    return decorate


def send_order_change(
    broker: str, send: Callable[[], tuple[Any, int]]
) -> tuple[Any, int]:
    """A broker's modify or cancel, ``(response, status)``, that says "log in again".

    A refused token changed nothing at the broker, so a failed answer (or a plugin
    that raised on it) is replaced; a success is passed through.
    """
    with watch_for_refused_token() as refused:
        try:
            response, status = send()
        except Exception:
            if not refused:
                raise
            response, status = None, 500
    if refused and status != 200:
        response = {"status": "error", "message": session_ended_message(broker)}
    return response, status


SESSION_ENDED_FOR_APIKEY = "Your broker session has ended. Log in to your broker again in OpenAlgo."
_INVALID_APIKEY = "Invalid openalgo apikey"


def explain_apikey_refusal(message: Any, api_key: Any) -> Any:
    """``message``, or "log in again" when it blames a key that is in fact right.

    The services answer "Invalid openalgo apikey" for both a wrong key and a
    right one whose broker session was logged out, revoked or rolled over.
    """
    if message != _INVALID_APIKEY or not isinstance(api_key, str) or not api_key:
        return message
    from database.auth_db import verify_api_key

    return SESSION_ENDED_FOR_APIKEY if verify_api_key(api_key) else message


#: The /api/v1 calls that change something at the broker.
_ORDER_ENDPOINTS = frozenset(
    """placeorder placesmartorder basketorder splitorder optionsorder optionsmultiorder
    closeposition modifyorder cancelorder cancelallorder placegttorder modifygttorder
    cancelgttorder""".split()
)
#: One ping a quarter hour: a strategy resends, the trader needs telling once.
_ALERTED = LockedTTLCache(maxsize=256, ttl=900)


def alert_unsent_order(message: Any, api_key: Any, order: Any) -> None:
    """Ping the trader when an order was dropped because the broker session had ended.

    The sender is often a webhook nobody reads (TradingView), or one already
    answered "queued" (Chartink), so the 403 alone tells no one.
    """
    if message != _INVALID_APIKEY or not isinstance(api_key, str) or not api_key:
        return
    from database.auth_db import verify_api_key
    from events.agent_events import NeedsYouEvent
    from utils.event_bus import bus

    user = verify_api_key(api_key)
    if not user or user in _ALERTED:
        return
    _ALERTED[user] = True
    said = order if isinstance(order, dict) else {}
    what = " ".join(str(said.get(key) or "") for key in ("action", "quantity", "symbol")).split()
    bus.publish(
        NeedsYouEvent(
            username=user,
            bot=str(said.get("strategy") or "An API order"),
            kind="sign_in",
            subject="Broker login ended: an order was not sent",
            text=f"{' '.join(what) or 'An order'} was not sent. {SESSION_ENDED_FOR_APIKEY}",
        )
    )


def explain_apikey_response(response):
    """``after_request`` hook for /api/v1: the same, on the way out. The status stays 403."""
    from flask import request

    if response.status_code != 403 or not response.is_json:
        return response
    body = response.get_json(silent=True)
    if not isinstance(body, dict):
        return response
    sent = request.get_json(silent=True) if request.is_json else None
    api_key = (
        ((sent or {}).get("apikey") if isinstance(sent, dict) else None)
        or request.args.get("apikey")
        or request.headers.get("X-API-KEY")
    )
    if request.path.rstrip("/").rsplit("/", 1)[-1] in _ORDER_ENDPOINTS:
        alert_unsent_order(body.get("message"), api_key, sent)
    explained = explain_apikey_refusal(body.get("message"), api_key)
    if explained != body.get("message"):
        response.set_data(json.dumps({**body, "message": explained}))
    return response
