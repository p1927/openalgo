"""Fork (Trade D781): a resent webhook alert runs once, when its sender asks for that.

A sender asks in one of two ways: a ``dedupe_id`` written into the alert, or
``?dedupe=triggered_at`` on the webhook address, which uses ChartInk's own stamp.
Without either nothing here applies. The key covers the whole alert, so two alerts
that differ in anything are two signals, whatever id they carry.

A delivery is claimed while it runs (in memory, so a crash leaves nothing behind)
and remembered on disk for ``WINDOW_SECONDS`` if it succeeded, or if it failed
after sending orders (a resend would send them again). Any other failure forgets
it, and an unreadable store lets the alert run: an alert is never dropped for one
that did nothing.
"""

import hashlib
import json
import threading
import time

from sqlalchemy import Column, Float, MetaData, String, Table, delete, select

from database.engine_factory import create_db_engine
from utils.lazy import LazyInit
from utils.logging import get_logger

logger = get_logger(__name__)

WINDOW_SECONDS = 300

_engine = LazyInit(lambda: create_db_engine(), "webhook alert dedupe engine")
_lock = threading.Lock()
_pending: set[str] = set()
_seen = Table(
    "webhook_alert_dedupe",
    MetaData(),
    Column("key", String(64), primary_key=True),
    Column("seen_at", Float, nullable=False),
)


def _db():
    engine = _engine.get()
    _seen.create(engine, checkfirst=True)
    return engine


def key_of(scope: str, alert, args) -> str | None:
    """The delivery's key, or None when the sender did not ask for deduplication."""
    if not isinstance(alert, dict):
        return None
    own_id = str(alert.get("dedupe_id") or "").strip()
    stamp = str(alert.get("triggered_at") or "").strip()
    if not own_id and not (args.get("dedupe") == "triggered_at" and stamp):
        return None
    body = json.dumps(alert, sort_keys=True, default=str)
    return hashlib.sha256(f"{scope}\n{body}".encode()).hexdigest()


def claim(key: str | None) -> str | None:
    """Take a delivery to run it.

    Returns:
        None to run it; ``"done"`` if it already succeeded inside the window;
        ``"running"`` if a copy of it is running now.
    """
    if key is None:
        return None
    with _lock:
        if key in _pending:
            return "running"
        try:
            with _db().connect() as conn:
                seen = conn.execute(select(_seen.c.seen_at).where(_seen.c.key == key)).scalar()
            if seen is not None and time.time() - seen < WINDOW_SECONDS:
                return "done"
        except Exception:
            logger.exception("Could not read the alert dedupe store; running the alert")
        _pending.add(key)
    return None


def finish(key: str | None, succeeded: bool) -> None:
    """End a claimed delivery, remembering it only if it succeeded."""
    if key is None:
        return
    with _lock:
        _pending.discard(key)
        if not succeeded:
            return
        try:
            now = time.time()
            with _db().begin() as conn:
                conn.execute(
                    delete(_seen).where(
                        (_seen.c.key == key) | (_seen.c.seen_at <= now - WINDOW_SECONDS)
                    )
                )
                conn.execute(_seen.insert().values(key=key, seen_at=now))
        except Exception:
            logger.exception("Could not remember an alert; a resend of it will run again")


def answer(verdict: str) -> tuple[dict, int]:
    """The reply to a delivery :func:`claim` refused, logged for the trader."""
    if verdict == "done":
        status, code = "success", 200
        message = (
            f"Duplicate alert: the same alert was accepted in the last {WINDOW_SECONDS} seconds, "
            "so nothing was placed."
        )
    else:
        status, code = "error", 409
        message = "The same alert is still being processed; nothing was placed for this copy."
    logger.warning(message)
    return {"status": status, "message": message, "duplicate": True}, code
