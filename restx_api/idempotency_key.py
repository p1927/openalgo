"""Fork sidecar: the optional client idempotency key on order requests and Flow Run Now.

A client makes one ``idempotency_key`` per intent and sends the same one again when it got no clear
answer. The first request runs; a repeat is answered with the first one's stored reply (marked
``replayed``), or "outcome unknown" while there is none, and places nothing. A request that definitely
did nothing releases its key. No key: nothing here runs. Two different keys always place two orders,
so an intentional repeat is never blocked (Trade docs/DECISIONS.md D850).

Routes wear :func:`idempotent` under their rate limit; schemas take the field through
:class:`IdempotencyKeyMixin`, which drops it before the order goes on.
"""

import functools
import hashlib
import json
from collections.abc import Callable
from typing import Any

from flask import Response, jsonify, make_response, request, session
from marshmallow import fields, post_load, validate

from database import action_center_db, idempotency_db
from database.auth_db import verify_api_key
from utils.logging import get_logger

logger = get_logger(__name__)

MAX_KEY_LENGTH = 128
#: Not part of what was asked: credentials, the key itself, and the live price the scalping page adds.
_NOT_THE_ORDER = frozenset({"apikey", "idempotency_key", "csrf_token", "ltp"})

UNKNOWN_MESSAGE = (
    "This order was already sent and is still in progress, or its outcome is unknown. Nothing new was "
    "sent. Check the order book before placing it again."
)
REUSED_MESSAGE = (
    "This idempotency key was already used for a different order, so nothing was sent. Send the new "
    "order with a new key."
)
BAD_KEY_MESSAGE = f"idempotency_key must be 1 to {MAX_KEY_LENGTH} characters of text"
STORE_DOWN_MESSAGE = "OpenAlgo could not record this order's idempotency key, so nothing was sent. Try again in a moment."


class IdempotencyKeyMixin:
    idempotency_key = fields.Str(
        load_default=None,
        validate=validate.Length(min=1, max=MAX_KEY_LENGTH),
        allow_none=True,
    )

    @post_load
    def _drop_idempotency_key(self, data, **kwargs):
        data.pop("idempotency_key", None)
        return data


def api_key_owner(data: dict[str, Any]) -> str | None:
    """The user an API request acts for, or None (the route then answers its own refusal)."""
    api_key = data.get("apikey")
    return verify_api_key(api_key) if isinstance(api_key, str) and api_key else None


def session_owner(data: dict[str, Any]) -> str | None:
    """The logged-in user of a browser request."""
    return session.get("user")


def _refusal(status: int, message: str, **extra: Any) -> Response:
    return make_response(jsonify({"status": "error", "message": message, **extra}), status)


def _reached_broker(reply: Any) -> bool:
    """Whether any part of a reply names an order that is, or may be, at the broker: an order id, a
    partly sent sliced exit, or an unclear outcome, on the reply itself or on any leg or slice."""
    if isinstance(reply, list):
        return any(_reached_broker(item) for item in reply)
    if not isinstance(reply, dict):
        return False
    if reply.get("orderid") or reply.get("orderids") or reply.get("outcome_unknown"):
        return True
    return "closed_quantity" in reply or any(_reached_broker(part) for part in reply.values())


def _did_nothing(status: int, body: Any) -> bool:
    """A refusal, or a reply whose every leg was refused, with nothing of it at the broker."""
    if _reached_broker(body):
        return False
    if 400 <= status < 500:
        return True
    results = body.get("results") if isinstance(body, dict) else None
    return (
        status < 300
        and isinstance(results, list)
        and bool(results)
        and all(isinstance(leg, dict) and leg.get("status") == "error" for leg in results)
    )


def _rejected_before_sending(body: dict[str, Any]) -> bool:
    """Whether a stored "queued for approval" reply names an order since rejected, which sent nothing."""
    if body.get("mode") != "semi_auto" or not body.get("pending_order_id"):
        return False
    order = action_center_db.get_pending_order_by_id(body["pending_order_id"])
    return order is not None and order.status == "rejected"


def first_delivery(source: str, message_id: str) -> bool:
    """Whether a chat message, or the message a button belongs to, is acted on for the first time.

    Kept 24 h, across restarts. A store that fails reads as first: what runs behind this can be an
    exit, which must not be blocked.
    """
    try:
        return idempotency_db.claim(source, message_id, "") is None
    except Exception:
        logger.exception("Could not record a chat message as acted on")
        return True


def idempotent(
    operation: str, owner: Callable[[dict[str, Any]], str | None] = api_key_owner
) -> Callable:
    """Run a route at most once per (owner, operation, ``idempotency_key``).

    Args:
        operation: Name of what the route does; a route argument may be named in braces.
        owner: Who the key belongs to, read from the request body.

    Returns:
        The decorator.
    """

    def decorate(view: Callable) -> Callable:
        @functools.wraps(view)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            data = request.get_json(silent=True)
            key = data.get("idempotency_key") if isinstance(data, dict) else None
            if key is None:
                return view(*args, **kwargs)
            if not (isinstance(key, str) and 0 < len(key) <= MAX_KEY_LENGTH):
                return _refusal(400, BAD_KEY_MESSAGE)
            who = owner(data)
            if who is None:
                return view(*args, **kwargs)
            scope = f"{who}:{operation.format(**kwargs)}"
            asked = {k: v for k, v in data.items() if k not in _NOT_THE_ORDER}
            fingerprint = hashlib.sha256(json.dumps(asked, sort_keys=True).encode()).hexdigest()
            try:
                held = idempotency_db.claim(scope, key, fingerprint)
                if (
                    held is not None
                    and held.fingerprint == fingerprint
                    and held.status_code is not None
                    and _rejected_before_sending(json.loads(held.response))
                ):
                    # Only the stale reply goes: a concurrent resend's fresh claim stays.
                    idempotency_db.forget(scope, key, response=held.response)
                    held = idempotency_db.claim(scope, key, fingerprint)
            except Exception:
                logger.exception("Could not claim an idempotency key; refusing the order")
                return _refusal(409, STORE_DOWN_MESSAGE)

            if held is not None:
                if held.fingerprint != fingerprint:
                    return _refusal(409, REUSED_MESSAGE)
                if held.status_code is None:
                    return _refusal(503, UNKNOWN_MESSAGE, outcome_unknown=True)
                body = {**json.loads(held.response), "replayed": True}
                return make_response(jsonify(body), held.status_code)

            # A view that raises leaves the key held: nobody knows what it did.
            response = make_response(view(*args, **kwargs))
            body = response.get_json(silent=True)
            try:
                if _did_nothing(response.status_code, body):
                    idempotency_db.forget(scope, key)
                elif isinstance(body, dict):
                    idempotency_db.finish(scope, key, response.status_code, json.dumps(body))
            except Exception:
                # The key stays held, so a repeat reads "outcome unknown" and places nothing.
                logger.exception("Could not store the reply for an idempotency key")
            return response

        return wrapper

    return decorate
