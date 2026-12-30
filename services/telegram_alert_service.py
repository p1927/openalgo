"""
Telegram Alert Service for Order Notifications
Handles sending of order-related alerts to users via Telegram.

Uses httpx.Client (synchronous) to call the Telegram Bot API directly,
avoiding asyncio entirely. This prevents greenlet/eventlet conflicts
under Gunicorn + eventlet deployments.
"""

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import httpx

from database.auth_db import get_username_by_apikey
from database.telegram_db import (
    add_notification,
    get_pending_notifications,
    get_all_telegram_users,
    get_bot_config,
    get_telegram_user_by_username,
    mark_notification_sent,
)
from services.alerts.formatting import (
    BOT_REPORT,
    SEPARATOR,
    STOP_EXIT_NOTICE,
    AlertMessage,
    build_message,
)
from utils.logging import get_logger, redact_outbound

logger = get_logger(__name__)

# Thread pool for non-blocking dispatch
alert_executor = ThreadPoolExecutor(max_workers=5, thread_name_prefix="telegram_alert")

# Synchronous HTTP client for Telegram Bot API calls (thread-safe)
_http_client = httpx.Client(timeout=30.0)

_MARKDOWN = re.compile(r"([_*`\[])")


def _escape_markdown(text: str) -> str:
    return _MARKDOWN.sub(r"\\\1", text)


#: Body lines whose value Telegram shows as code, so it can be tapped to copy.
_CODE_LINE = re.compile(r"^(Symbol|Underlying|Order ID): (.+)$")
#: The symbol of a basket or options leg line.
_LEG_LINE = re.compile(r"^(\[(?:OK|X)\]) ([^ :]+)(.*)$")


def _code(value: str) -> str:
    return f"`{value.replace('`', '')}`"


def _render_line(line: str) -> str:
    if match := _CODE_LINE.match(line):
        return f"{match[1]}: {_code(match[2])}"
    if match := _LEG_LINE.match(line):
        return f"{match[1].replace('[', _escape_markdown('['))} {_code(match[2])}{_escape_markdown(match[3])}"
    return _escape_markdown(line)


def render_message(message: AlertMessage) -> str:
    """The shared alert in Telegram's Markdown: every value escaped, symbols and order ids as code."""
    lines = [f"*{_escape_markdown(message.title)}*"]
    if message.banner is None:  # a notice, or an event that could not be read
        lines.extend(_escape_markdown(line) for line in message.lines)
        return "\n".join(lines)
    if message.strategy:  # nothing can be escaped inside bold: drop what would end it
        lines.append(f"Strategy: *{str(message.strategy).replace('*', '')}*")
    lines.extend(
        [f"*{message.banner}*", SEPARATOR, *(_render_line(line) for line in message.lines)]
    )
    return "\n".join(lines)


TELEGRAM_API_BASE = "https://api.telegram.org"

#: Fork: alerts somebody has to act on. Saved before the first send, and retried for a day.
_MUST_ARRIVE = frozenset({BOT_REPORT, STOP_EXIT_NOTICE})
_MUST_PRIORITY = 9
_RETRY_SECONDS = 60
_retry_lock = threading.Lock()
_drain_lock = threading.Lock()
_retry_timer: threading.Timer | None = None


class TelegramAlertService:
    """Service for sending order-related alerts via Telegram"""

    def __init__(self):
        self.enabled = True

    def _get_bot_token(self) -> str | None:
        """Get bot token from database config."""
        try:
            config = get_bot_config()
            if config and config.get("bot_token"):
                return config["bot_token"]
        except Exception as e:
            logger.error(f"Failed to get bot token: {e}")
        return None

    def is_bot_active(self) -> bool:
        """Whether the Telegram bot is currently started.

        The persisted bot config (`is_active`) is the source of truth — it is set
        True on start_bot() and False on stop_bot(). Automatic alerts (order
        events, Flow alerts) and the agent's replies in Telegram are sent
        through a separate HTTP path that does not depend on the polling bot,
        so without this gate they would keep firing while the bot is stopped
        (GitHub issue #1577). Explicit, human-initiated
        sends (the /telegram admin test/broadcast buttons, the /notify API) do
        not use this gate.
        """
        try:
            config = get_bot_config()
            return bool(config and config.get("is_active"))
        except Exception as e:
            logger.exception(f"Failed to read bot config for alert gating: {e}")
            return False

    def send_alert_sync(self, telegram_id: int, message: str) -> bool:
        """
        Send alert via synchronous HTTP call to Telegram Bot API.

        Uses httpx.Client directly — no asyncio, no greenlet boundary crossing.
        Safe under Gunicorn + eventlet.
        """
        try:
            bot_token = self._get_bot_token()
            if not bot_token:
                logger.error("No bot token configured, queueing notification")
                self._queue_failed(telegram_id, message)
                return False

            resp = self._post_message(
                bot_token, {"chat_id": telegram_id, "text": message, "parse_mode": "Markdown"}
            )

            if resp.status_code == 200:
                logger.info(f"Telegram notification sent to {telegram_id}")
                self._send_queued(telegram_id, bot_token)
                return True

            logger.error(f"Telegram API error {resp.status_code}: {resp.text}")
            self._queue_failed(telegram_id, message)
            return False

        except httpx.TimeoutException:
            logger.error("Timeout sending telegram notification")
            self._queue_failed(telegram_id, message)
            return False
        except Exception as e:
            logger.exception(f"Error sending telegram alert: {e}")
            self._queue_failed(telegram_id, message)
            return False

    def _post_message(self, token: str, payload: dict[str, Any]) -> httpx.Response:
        """The one request of this service to the Bot API: redacted, and sent again as
        plain text when Telegram cannot parse its Markdown."""
        url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
        resp = _http_client.post(url, json=redact_outbound(payload))
        if (
            "parse_mode" in payload
            and resp.status_code == 400
            and "can't parse entities" in resp.text
        ):
            logger.warning(f"Telegram Markdown parse error, retrying as plain text: {resp.text}")
            plain = {key: value for key, value in payload.items() if key != "parse_mode"}
            resp = _http_client.post(url, json=redact_outbound(plain))
        return resp

    def _queue_failed(self, telegram_id: int, message: str) -> None:
        add_notification(telegram_id, message, priority=8)
        self._schedule_retry()

    def keep_and_send(self, telegram_id: int, message: str) -> None:
        """Save an alert that must arrive, then send it: a restart or an outage leaves it queued."""
        if not add_notification(telegram_id, message, priority=_MUST_PRIORITY):
            alert_executor.submit(self.send_alert_sync, telegram_id, message)  # no queue: one try
            return
        self.retry_queued()

    def _schedule_retry(self) -> None:
        """One timer at a time; it runs :meth:`retry_queued`, which sets the next while anything waits."""
        global _retry_timer
        with _retry_lock:
            if _retry_timer is not None and _retry_timer.is_alive():
                return
            _retry_timer = threading.Timer(_RETRY_SECONDS, self.retry_queued)
            _retry_timer.daemon = True
            _retry_timer.start()

    def retry_queued(self) -> None:
        """Send what waits, for every chat, and come back later for what still does not go."""
        global _retry_timer
        with _retry_lock:
            if _retry_timer is threading.current_thread():
                _retry_timer = None
        token = self._get_bot_token()
        chats = set()
        if token:
            chats = {queued["telegram_id"] for queued in get_pending_notifications()}
            for telegram_id in chats:
                self._send_queued(telegram_id, token)
        if not token or (chats and get_pending_notifications()):
            self._schedule_retry()

    def _send_queued(self, telegram_id: int, token: str) -> None:
        """Send what is queued for this chat. An order alert older than an hour is dropped (it would read
        as news); one that must arrive is kept a day. A stopped bot sends nothing queued (issue 1577)."""
        if not self.is_bot_active():
            return
        with _drain_lock:  # two drains would send one row twice
            try:
                for queued in get_pending_notifications():
                    if queued["telegram_id"] != telegram_id:
                        continue
                    must = queued.get("priority", 0) >= _MUST_PRIORITY
                    if datetime.utcnow() - queued["created_at"] > timedelta(
                        hours=24 if must else 1
                    ):
                        if must:
                            logger.error(
                                f"Telegram alert {queued['id']} never delivered, dropped after a day"
                            )
                        mark_notification_sent(queued["id"], False, "expired")
                        continue
                    payload = {"chat_id": telegram_id, "text": queued["message"]}
                    # As the first try did; markup Telegram refuses goes out plain.
                    payload["parse_mode"] = "Markdown"
                    resp = self._post_message(token, payload)
                    if resp.status_code != 200:
                        logger.error(f"Telegram API error {resp.status_code}: {resp.text}")
                        if resp.status_code == 400:  # this message is refused: it waits, the rest go
                            continue
                        return
                    mark_notification_sent(queued["id"], True)
            except Exception:
                logger.exception("Could not resend queued telegram alerts")

    def send_order_alert(
        self,
        order_type: str,
        order_data: dict[str, Any],
        response: dict[str, Any],
        api_key: str | None = None,
        username: str | None = None,
    ):
        """
        Send order alert to telegram user (non-blocking)

        Args:
            order_type: Type of order (placeorder, basketorder, etc.)
            order_data: Original order data
            response: Order response
            api_key: API key to identify user
            username: The trader, when the alert names one, as a bot report
                does; else found from the API key
        """
        try:
            logger.info(
                f"Telegram alert triggered for {order_type}, response: {response.get('status', 'unknown')}"
            )

            # Skip if alerts are disabled
            if not self.enabled:
                logger.debug("Telegram alerts are disabled globally")
                return

            # Skip if the bot is stopped — stopping the bot must also stop
            # outbound order alerts (GitHub issue #1577).
            if not self.is_bot_active():
                logger.debug("Telegram bot is stopped; skipping order alert")
                return

            # Get username from API key
            api_key_used = api_key or order_data.get("apikey")

            if not username and api_key_used:
                logger.debug(
                    f"Looking up username for API key (first 10 chars): {api_key_used[:10] if api_key_used else 'None'}..."
                )
                username = get_username_by_apikey(api_key_used)
                logger.debug(f"Username lookup result: {username}")
            elif not username:
                logger.warning("No API key provided for telegram alert")

            if not username:
                logger.warning(
                    f"No username found for telegram alert - api_key present: {bool(api_key_used)}, api_key_length: {len(api_key_used) if api_key_used else 0}"
                )
                # Try to get username from session if available
                try:
                    from flask import has_request_context, session

                    if has_request_context() and session.get("user"):
                        username = session.get("user")
                        logger.info(f"Using username from session: {username}")
                except Exception:
                    pass

                if not username:
                    return

            # Get telegram user
            telegram_user = get_telegram_user_by_username(username)
            if not telegram_user:
                logger.info(f"No telegram user linked for username: {username}")
                return
            if not telegram_user.get("notifications_enabled"):
                logger.info(f"Notifications disabled for telegram user: {username}")
                return

            logger.info(
                f"Sending telegram alert to user {username} (telegram_id: {telegram_user['telegram_id']})"
            )

            # Format message
            message = render_message(
                build_message(order_type, order_data, response, every_leg=True)
            )

            # Send alert in thread pool (non-blocking)
            telegram_id = telegram_user["telegram_id"]
            logger.info(f"Queueing alert via thread pool for telegram_id: {telegram_id}")
            if order_type in _MUST_ARRIVE:
                alert_executor.submit(self.keep_and_send, telegram_id, message)
            else:
                alert_executor.submit(self.send_alert_sync, telegram_id, message)

            logger.info(f"Telegram alert queued successfully for {order_type}")

        except Exception as e:
            # Log error but don't raise - we don't want to affect order processing
            logger.error(f"Error queuing telegram alert: {e}", exc_info=True)

    # Backward compatibility wrapper
    _send_alert_sync_wrapper = send_alert_sync

    def send_broadcast_alert(self, message: str, filters: dict | None = None):
        """Send broadcast alert to multiple users"""
        try:
            users = get_all_telegram_users(filters)

            for user in users:
                if user.get("notifications_enabled"):
                    telegram_id = user["telegram_id"]
                    alert_executor.submit(self._send_alert_sync_wrapper, telegram_id, message)

        except Exception as e:
            logger.exception(f"Error sending broadcast alert: {e}")

    def toggle_alerts(self, enabled: bool):
        """Enable or disable telegram alerts"""
        self.enabled = enabled
        logger.info(f"Telegram alerts {'enabled' if enabled else 'disabled'}")


# Initialize global instance
telegram_alert_service = TelegramAlertService()
