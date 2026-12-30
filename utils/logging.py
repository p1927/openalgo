import json
import logging
import os
import re
import sys
import threading
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import Optional

from flask import session
from werkzeug.wsgi import ClosingIterator

from utils import real_threading as _real_threading
from utils.url_redaction import redact_url_credentials


def _create_real_lock(self) -> None:
    """Give every logging handler a REAL lock instead of eventlet's green one.

    ``logging.Handler`` serialises emit() with a lock it builds in __init__.
    Under gunicorn+eventlet the app is imported after monkey-patching, so that
    lock is a green semaphore owned by the hub, and it can only be handed
    between greenlets.

    Every real OS thread in this project logs: the websocket client's asyncio
    loop, the Telegram bot thread and its Kaleido renderer, the broker snapshot
    feed threads. The moment one of them logs while a greenlet holds the same
    handler lock, the hub tries to resume a waiter belonging to another thread,
    raises ``greenlet.error: Cannot switch to a different thread`` inside
    ``fire_timers``, and leaves that thread blocked on the handler **forever**.
    The give-away beforehand is ``AttributeError: 'StreamHandler' object has no
    attribute 'lock'`` on unrelated requests. See issues #1569 and #1402.

    A real lock is held only for the duration of one emit, and it is the same
    lock the dev server has always used, where nothing is patched.

    Patched on the class so it also covers handlers this project does not
    create: gunicorn's, Flask's, and any third-party library's.

    The lock is also registered for re-initialisation after ``fork()``, as
    CPython's own ``createLock`` does. Without that, a child forked while
    another thread was mid-emit (``subprocess`` with ``preexec_fn`` forks, and
    under gthread many threads log at once) inherits the handler lock held by
    a thread that does not exist in the child, and deadlocks on its first log
    line. The registration helper is private to ``logging``, so its absence
    is tolerated.
    """
    self.lock = _real_threading.RLock()
    try:
        logging._register_at_fork_reinit_lock(self)
    except AttributeError:
        pass


logging.Handler.createLock = _create_real_lock

# Handlers built before this module was imported still hold a green lock.
# Re-lock whatever is already attached anywhere in the tree.
for _logger in [logging.getLogger()] + [
    logging.getLogger(_name) for _name in list(logging.root.manager.loggerDict)
]:
    for _handler in list(getattr(_logger, "handlers", ())):
        _handler.createLock()

# Load environment variables if .env file exists
try:
    from dotenv import load_dotenv

    env_path = os.path.join(os.path.dirname(__file__), "..", ".env")
    if os.path.exists(env_path):
        load_dotenv(dotenv_path=env_path, override=False)
except ImportError:
    pass

try:
    from colorama import Back, Fore, Style, init

    # Initialize colorama for Windows compatibility
    init(autoreset=True)
    COLORAMA_AVAILABLE = True
except ImportError:
    COLORAMA_AVAILABLE = False

def _looks_secret(word: str, first: bool) -> bool:
    """Whether a word after an unlabelled "bearer" is a credential rather than prose."""
    word = word.rstrip(".")
    if len(word) >= 16:
        return True
    if first:  # anything but an ordinary word: digits, ALLCAPS, mIxEd, punctuation inside
        return bool(word) and not re.fullmatch(r"[A-Za-z][a-z]*(?:['-][A-Za-z][a-z]*)*", word)
    mixed = re.search(r"[a-z]", word) and re.search(r".[A-Z]", word)
    return len(word) >= 6 and bool(re.search(r"\d", word) or mixed)


def _mask_bearer(found: re.Match) -> str:
    """In an Authorization header every word is credential. In prose ("bearer bonds rose")
    only a run holding something credential-shaped in its first three words is masked, up
    to the last such word. ponytail: an all-lowercase token under 16 letters with no header
    name in front of it is read as prose."""
    head = (found["label"] or "") + found["scheme"]
    if found["label"]:
        return head + "[REDACTED]"
    words = list(re.finditer(r"[^:\s]+", found["run"]))[:3]
    ends = [w.end() for i, w in enumerate(words) if _looks_secret(w[0], i == 0)]
    return head + "[REDACTED]" + found["run"][ends[-1] :] if ends else found[0]


# Shapes a plain `name=value` rule cannot see, and words that are not credentials. The same block is in all
# three redactors (Trade http/redaction.py, Vibe-Trading tools/redaction.py, OpenAlgo utils/logging.py): D733, D737.
_CRED_NAMES = (
    r"(?:api[_-]?(?:key|secret)(?:[_-](?:market|pepper|id))?|secret(?:[_-]?key)?(?:[_-]base)?|token|password|passwd"
    r"|passphrase|private[_-]?key|app[_-]?key|access[_-]?key|authorization|cookie|pepper|user[_-]?session|api[_-]session[_-]key|uniquekey|appidkey)"
)
#: A quoted value, to its closing quote: plain, escaped (JSON inside JSON), bytes or the first of a list.
_QUOTED_VALUE = (
    r"(?P<prefix>(?:" + _CRED_NAMES + r"|(?<=[\"'])(?:totp|otp|m?pin|sid|checksum|jkey|auth)(?=\\*[\"']))"
    r"(?:\\*[\"'])?\s*[:=]\s*(?:[\[(]\s*)?(?:b(?=\\*[\"']))?(?P<quote>\\*[\"']))"
    r"(?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\r\n]))+)(?=(?P=quote))"
)
_BARE_VALUE = (
    r"(?P<prefix>(?:api[_-]?(?:key|secret)[_-](?:market|pepper)|app[_-]?key|secret[_-]?key[_-]base"
    r"|user[_-]?session|api[_-]session[_-]key|uniquekey|appidkey|\b(?:mpin|totp|checksum))\s*=\s*)(?P<value>(?!\*\*\*|\[redacted\]|<redacted>)[^\s'\",;&{}\[\]()<>]{4,})"
)
_TUPLE_VALUE = (  # ('x-api-key', 'value'), a header list
    r"(?P<prefix>[\"'][\w\-]*(?:api[_-]?key|secret|token|password|authorization|cookie|x-auth(?:-key)?)[\"']\s*,\s*b?"
    r"(?P<quote>[\"']))(?P<value>(?=[^\"'\r\n]*\d)[^\"'\r\n]{12,})(?=(?P=quote))"
)
_ENCODED_QUERY = (  # ...%3Fapi_key%3Dvalue%26...
    r"(?P<prefix>(?:%3F|%26|%23|[?&])(?:api[_-]?(?:key|secret)|access_token|auth_token|refresh_token|request_token"
    r"|client_secret|token|secret|password|auth_code|enctoken)%3D)(?P<value>(?:(?!%26|%23)[^\s&#'\"<>]){4,})"
)
#: A letter, digit, `_` or `-` written as a unicode escape, as a key name in raw JSON may be (D742).
_NAME_ESCAPE = re.compile(r"(?<!\\)\\+u00(2d|5f|3\d|4[1-9a-f]|5[0-9a]|6[1-9a-f]|7[0-9a])", re.IGNORECASE)
_COMMA_CHAR = r"(?:(?!&[\w.\-%]*=)[^\s'\",;{}\[\]()<>])"
_COMMA_VALUE = (  # password=ab,cd: a comma not followed by `name=` or a space belongs to the password
    r"(?P<prefix>(?:password|passwd|passphrase)\s*[=:]\s*)(?P<value>(?!\*\*\*|\[redacted\]|<redacted>)"
    + _COMMA_CHAR + r"+(?:,(?![\w.\-]*[=:])" + _COMMA_CHAR + r"+)+)"
)
_CURL_USER = (  # curl -u user:password, as typed or as an argv list
    r"(?P<prefix>(?<=[\s'\"])(?:-[a-z]{0,6}u|--(?:proxy-)?user)(?:['\"]\s*,\s*|\s*=\s*|\s*)\\*(?P<quote>['\"])?"
    r"[^\s:'\"\\]{1,128}:)(?!\*\*\*|\[redacted\]|<redacted>)(?P<value>(?(quote)(?:(?!(?P=quote))[^\r\n\\])+|[^\s'\"\\]+))"
)
_X_AUTH = (  # X-Auth: value, X-Auth-Key: value
    r"(?P<prefix>(?<![a-z0-9])x[_-]auth(?:[_-]key)?(?:\\*[\"'])?\s*[:=]\s*(?:b(?=[\"']))?(?:\\*[\"'])?"
    r"(?:(?:bearer|basic|token)\s+)?)(?P<value>(?!\*\*\*|\[redacted\]|<redacted>|(?:bearer|basic|token)\s)"
    r"[^\s'\",;{}\[\]()<>\\]{4,})"
)
_ECHOED_KEY = (  # a provider quoting the key back: "detected your API key as X", "Invalid api key 'X'"
    r"(?P<prefix>\b(?:api[ _-]?(?:key|secret)|access[ _-]?token)(?:\s+(?:as|is|provided))?\s*:?\s+[\"']?)"
    r"(?P<value>(?=[\w\-]*\d)(?=[\w\-]*[A-Za-z])[\w\-]{12,}|(?-i:[A-Z0-9]{16})(?![\w\-]))"
)
# Who the account is, as broker profile, funds, order and login bodies say it. OpenAlgo only: not part of the
# block the three redactors share. A quoted key (dict or JSON) is masked whatever its value; in prose only names
# that cannot mean OpenAlgo's own user or an OAuth app, and only before something shaped like an id.
_ACCOUNT_KEY = (
    r"(?<=[\"'])(?:dhanClientId|dhan_client_id|x-client-code|client[_-]?(?:id|code)|user_?(?:id|name|shortname)"
    r"|uid|uname|user|login_?id|fy_id|uccid|ucc|vendor_?code|dhanClient(?:Name|Ucc)|(?:broker|marketdata)_user_?id|preferred_username"
    # Credentials brokers send under keys the shared block does not know (Nuvama, 5Paisa, AliceBlue, Groww).
    r"|pwd|(?-i:Key|EncryKey)|session_?id|wsSess|jwt|sig"
    r"|(?:act|acc|usr|acct)_?id|account_?(?:id|number)|placed_by|email(?:_id)?|mobile(?:_?number|_?no)?"
    r"|phone(?:_?number)?|pan(?:_?number|_no)?|greetingName|bank_?account(?:_?number|_no)?|ifsc|dp_?id|boid)"
    r"\\*[\"']\s*:\s*"
)
_ACCOUNT_QUOTED = (
    r"(?P<prefix>" + _ACCOUNT_KEY + r"(?P<quote>\\*[\"']))(?P<value>(?:(?!(?P=quote))(?:\\.|[^\\\r\n]))+)(?=(?P=quote))"
)
_ACCOUNT_NUMBER = r"(?P<prefix>" + _ACCOUNT_KEY + r")(?P<value>\d{4,})"
_ACCOUNT_LABELLED = (  # Client ID: X, UCC: X, Mobile: 98765***, &clientId=X
    r"(?P<prefix>(?:dhanClientId|\bclient ?id|\bclient_?code|\bucc|\b(?:mobile|phone)(?: ?number|_?no)?)\s*[:=]\s*)"
    r"(?P<value>(?=[\w+*\-]*\d)[\w+*\-]{4,})"
)
#: The other names adapters use in prose: "uid X", "User ID: X", "for client X". Only before a value shaped like
#: a broker's id (a digit, at most 20 long), so OpenAlgo's own user and its 32-letter OAuth ids stay readable.
_ACCOUNT_ID_PROSE = (
    r"(?P<prefix>(?:\b(?:user[_ ]?id|uid|actid|client[_ ]?id|client[_ ]?code|ucc(?: from jwt)?)|\bfor (?:client|account))"
    r"(?: from (?:(?:feed )?token|BROKER_API_KEY))?(?:\s*[:=]\s*|\s+)'?)(?P<value>(?=[A-Za-z*+\-]*\d)[\w+*\-]{4,20}(?![\w+*\-]))"
)
_ACCOUNT_EMAIL = r"(?P<prefix>\bemail(?:_id)?\s*[:=]\s*)(?P<value>[^\s'\",;&<>()\[\]{}]+@[^\s'\",;&<>()\[\]{}]+)"
_STATUS_WORDS = frozenset(
    "expired missing required invalid incorrect revoked rejected unavailable none null true false not must empty"
    " please header".split()
)
_SENTENCE_WORDS = _STATUS_WORDS | {"is", "be", "are", "was", "at"}
#: An exchange-prefixed or F&O symbol, or `<instrument token>|<name>`: never a credential.
_SYMBOL = re.compile(
    r"(?:NSE|BSE|NFO|BFO|MCX|CDS)(?:_INDEX)?(?:[|:]|$)|\d+\|[A-Z]"
    r"|[A-Z][A-Z&\-]*\d{2}[A-Z]{3}(?:\d{2})?(?:\d+(?:\.\d+)?(?:CE|PE)|FUT)(?![A-Za-z0-9])"
)
_INSTRUMENT_NAME = re.compile(r"(?:token|(?<![a-z_\-])key)[^a-z]*$")
_LOGIN_TOKEN_NAME = re.compile(r"(?:access|auth|refresh|session|request|api|bearer|jwt|feed|enc|csrf|id)[_\-]?token[^a-z]*$")


def _is_prose(match: re.Match, value: str) -> bool:
    """Whether what follows a credential name is a message to read: a status word, a sentence, or (after a
    bare `token` / `key`) a broker's instrument token or symbol."""
    if value.rstrip(".,:!?").lower() in _STATUS_WORDS:
        return True
    words = value.split()
    if (
        len(words) >= 3
        and all(re.fullmatch(r"[A-Za-z]?[a-z]*[.,!?]?|\d+[.,]?", w) for w in words)
        and any(w.strip(".,!?").lower() in _SENTENCE_WORDS for w in words)
    ):
        return True
    name = match.string[max(0, match.start() - 16) : match.end("prefix")].lower()
    if _INSTRUMENT_NAME.search(name) and not _LOGIN_TOKEN_NAME.search(name):
        return value.isdigit() or bool(_SYMBOL.match(value))
    return False


def _mask_quoted(match: re.Match) -> str:
    value = match["value"]
    if (
        len(value) < 4
        or re.match(r"\*\*\*|\[redacted\]|<redacted>", value, re.IGNORECASE)
        # `Authorization: "Bearer x"` keeps its scheme word: the scheme rules mask it.
        or ("authorization" in match["prefix"].lower() and re.match(r"[\w\-]+\s+\S", value))
        or _is_prose(match, value)
    ):
        return match[0]
    return match["prefix"] + "[REDACTED]"


def _mask_value(match: re.Match) -> str:
    return match[0] if _is_prose(match, match["value"]) else match["prefix"] + "[REDACTED]"


def _mask_comma(match: re.Match) -> str:
    first = match["value"].split(",")[0].rstrip(".:!?").lower()
    return match[0] if first in _STATUS_WORDS else match["prefix"] + "[REDACTED]"


def _mask_curl(match: re.Match) -> str:
    # Only on a curl command: `git log -u HEAD:path` and `docker run -u uid:gid` use the same flag.
    near = match.string[max(0, match.start() - 500) : match.start()]
    return match["prefix"] + "[REDACTED]" if "curl" in near.lower() else match[0]


# Sensitive patterns to filter out.
#
# The patterns must match the forms the codebase actually emits, not just
# `key=value`. Python dict repr (`'apikey': 'X'`), JSON (`"apikey":"X"`),
# and shell-style (`apikey="X"`) all need to redact. The character class on
# the value side allows `\w \- . + / =` so JWTs and base64 tokens are fully
# consumed; the surrounding quote (if any) is preserved by anchoring on the
# prefix capture group.
SENSITIVE_PATTERNS = [
    # Bearer header tokens, run first so the broader pattern below doesn't
    # leave the bearer suffix exposed when wrapped in quotes.
    #
    # The value is not always a single word. Two brokers send a composite
    # credential: tradejini uses "Bearer <api_key>:<access_token>" and aliceblue
    # uses "Bearer <user_id> <session_id>". A [\w\-\.]+ value class stops at the
    # separator, so it redacted the harmless half and left the real secret in
    # the log. Continue across ':' and single spaces between word characters.
    # That still stops at a quote, comma or brace, so it cannot swallow the rest
    # of a headers dict.
    (
        r"(?P<label>authorization['\"]?\s*[:=]\s*['\"]?)?(?P<scheme>Bearer\s+)"
        r"(?P<run>[\w\-.+/~=]+(?:[:\s][\w\-.+/~=]+)*)",
        _mask_bearer,
    ),
    # The other schemes: Kite sends "token <api_key>:<access_token>", and the generic rule below would mask
    # only the word "token".
    (
        r"((?:authorization)[\\]*['\"]?\s*[:=]\s*[\\]*['\"]?(?:token|basic|apikey|api-key|digest|sso)\s+)"
        r"(?!\[REDACTED\]|<redacted>)[^\s'\",;}\]\\]+",
        r"\1[REDACTED]",
    ),
    (_CURL_USER, _mask_curl),
    (_COMMA_VALUE, _mask_comma),
    (_X_AUTH, _mask_value),
    (_QUOTED_VALUE, _mask_quoted),
    (_BARE_VALUE, _mask_value),
    (_TUPLE_VALUE, _mask_value),
    (_ENCODED_QUERY, _mask_value),
    (_ECHOED_KEY, _mask_value),
    (_ACCOUNT_QUOTED, _mask_quoted),
    (_ACCOUNT_NUMBER, _mask_value),
    (_ACCOUNT_LABELLED, _mask_value),
    # Not _mask_value: after "from token:" a number is the account's id, not an instrument token.
    (_ACCOUNT_ID_PROSE, r"\g<prefix>[REDACTED]"),
    (_ACCOUNT_EMAIL, _mask_value),
    # Legacy callback diagnostics also used prose rather than key=value:
    # "Received authorization code: X", "The request token is X", and
    # similar forms. Keep the useful label while removing the replayable
    # value. This is deliberately narrower than a generic ``code`` rule so
    # HTTP/status/error codes remain visible.
    (
        r"((?:received\s+(?:authorization\s+code|token[_-]?id)|the\s+(?:request\s+token|code)\s+is|oauth\s+callback\s+with\s+code)\s*:?\s*)(?!:?\s*(?:\[REDACTED\]|<redacted>))[^\s'\",;}\]]+",
        r"\1[REDACTED]",
    ),
    # In a URL query "&name=" starts the next parameter, so only the credential goes.
    # The short names are matched whole: the generic rule below used to take them
    # along with the rest of the query.
    (
        r"(?P<prefix>[?&](?:[\w.\-]*(?:api[_-]?key(?:[_-]?pepper)?|app[_-]?key|secret(?:[_-]?key)?|password|enctoken"
        r"|token|token[_-]?id|api[_-]?session|auth[_-]?code|authorization|cookie|pepper)"
        r"|totp|otp|m?pin|pwd|passwd|passphrase|checksum|signature|sig|jwt|jkey|key|sid|session[_-]?id|hash)=)"
        r"(?!\[REDACTED\]|<redacted>)(?P<value>(?:(?!&[\w.\-\[\]%]*=)[^\s'\",;}\]])+)",
        _mask_value,
    ),
    # Common credential keys in any of: key=val, key: val, 'key': 'val',
    # "key":"val", key="val". Includes broker-token aliases the codebase
    # actually logs (enctoken, feed_token, access_token, session_token).
    # Value class is a negated set so passwords with symbols (@!#$ ...) are
    # fully consumed; we stop at whitespace, quotes, and dict/JSON structure.
    (
        r"(?P<prefix>['\"]?(?:api[_-]?key[_-]?pepper|apca[_-]api[_-](?:key[_-]id|secret[_-]key)|api[_-]?key|app[_-]?key|secret[_-]?key|password|access[_-]?token|enctoken|feed[_-]?token|session[_-]?token|auth[_-]?token|api[_-]?session|token[_-]?id|request[_-]?token|auth[_-]?code|authorization|cookie|secret|pepper|token)['\"]?\s*[:=]\s*['\"]?)"
        r"(?!\[REDACTED\]|<redacted>|b['\"]|(?:token|basic|apikey|api-key|digest|sso|bearer)\s*\[REDACTED\])"
        r"(?P<value>[^\s'\",;}\]]+)",
        _mask_value,
    ),
]

# Color mappings for different log levels
if COLORAMA_AVAILABLE:
    LOG_COLORS = {
        "DEBUG": Fore.CYAN,
        "INFO": Fore.GREEN,
        "WARNING": Fore.YELLOW,
        "ERROR": Fore.RED,
        "CRITICAL": Fore.RED + Style.BRIGHT,
    }

    # Additional colors for components
    COMPONENT_COLORS = {
        "timestamp": Fore.BLUE,
        "module": Fore.MAGENTA,
        "reset": Style.RESET_ALL,
    }
else:
    LOG_COLORS = {}
    COMPONENT_COLORS = {}


class WerkzeugErrorFilter(logging.Filter):
    """Filter to suppress known Werkzeug development server errors that are not actionable."""

    # Patterns of error messages to suppress
    SUPPRESSED_PATTERNS = [
        "write() before start_response",  # SSE/streaming response race condition
        "greenlet.GreenletExit",  # Normal greenlet termination
    ]

    def filter(self, record) -> bool:
        """
        Filter out specific development server errors.

        Args:
            record (logging.LogRecord): The log record to check.

        Returns:
            bool: False if the record matches a suppressed pattern, True otherwise.
        """
        try:
            msg = str(record.msg)
            # Check if this is a suppressed error pattern
            for pattern in self.SUPPRESSED_PATTERNS:
                if pattern in msg:
                    return False

            # Also check exc_info if present
            if record.exc_info and record.exc_info[1]:
                exc_str = str(record.exc_info[1])
                for pattern in self.SUPPRESSED_PATTERNS:
                    if pattern in exc_str:
                        return False
        except Exception:
            pass

        return True


class WebSocketHandshakeFilter(logging.Filter):
    """Suppress noisy WebSocket handshake errors from short-lived connections."""

    SUPPRESSED_PATTERNS = [
        "opening handshake failed",
        "did not receive a valid HTTP request",
        "connection closed while reading HTTP request line",
    ]

    def filter(self, record) -> bool:
        """
        Filter out specific WebSocket handshake errors.

        Args:
            record (logging.LogRecord): The log record to check.

        Returns:
            bool: False if the record matches a suppressed pattern, True otherwise.
        """
        try:
            msg = str(record.getMessage())
            for pattern in self.SUPPRESSED_PATTERNS:
                if pattern in msg:
                    return False

            if record.exc_info and record.exc_info[1]:
                exc_str = str(record.exc_info[1])
                for pattern in self.SUPPRESSED_PATTERNS:
                    if pattern in exc_str:
                        return False
        except Exception:
            pass

        return True


#: Maskers for values no pattern can recognise, such as a saved key pasted
#: without a label. Each takes text and returns it masked, and must not log.
_EXTRA_REDACTORS: list[Callable[[str], str]] = []


def add_redactor(redactor: Callable[[str], str]) -> None:
    """Run ``redactor`` over every log line after the built-in patterns."""
    if redactor not in _EXTRA_REDACTORS:
        _EXTRA_REDACTORS.append(redactor)


def redact_text(text: str) -> str:
    """Apply every sensitive pattern to a piece of text."""
    text = redact_url_credentials(_NAME_ESCAPE.sub(lambda m: chr(int(m[1], 16)), text))
    for pattern, replacement in SENSITIVE_PATTERNS:
        text = re.sub(pattern, replacement, text, flags=re.IGNORECASE)
    for redactor in tuple(_EXTRA_REDACTORS):
        text = redactor(text)
    return text


#: The fields of a chat app's payload a person reads. Ids, tokens of buttons and URLs stay as they are.
_OUTBOUND_TEXT_KEYS = frozenset({"text", "caption", "content", "description", "alt_txt"})


def redact_flash(sender, message, category, **_extra) -> None:
    """``flask.message_flashed``: a flashed message is stored in the session cookie, which
    :func:`redact_error_response` does not see."""
    flashed = session.get("_flashes")
    if flashed and isinstance(message, str):
        masked = redact_text(message)
        if masked != message:
            flashed[-1] = (category, masked)
            session["_flashes"] = flashed


def redact_outbound(payload):
    """A chat message, or a chat app's API payload, with credentials masked in what a person
    reads. Each transport calls it where it hands the message to the chat app."""
    if isinstance(payload, str):
        return redact_text(payload)
    if isinstance(payload, list):
        return [redact_outbound(item) if isinstance(item, (dict, list)) else item for item in payload]
    if not isinstance(payload, dict):
        return payload
    return {
        key: redact_outbound(value)
        if isinstance(value, (dict, list)) or (key in _OUTBOUND_TEXT_KEYS and isinstance(value, str))
        else value
        for key, value in payload.items()
    }


_ERROR_PROSE_KEYS = frozenset({"message", "detail", "reason", "text"})
#: An object whose ``status``/``type``/``level``... says it failed: event payloads are shaped this way.
_FAILED_KEYS = ("status", "type", "level", "severity")
_FAILED_VALUES = ("error", "failed")
_MAYBE_ERROR = re.compile(r"err|fail", re.IGNORECASE)  # cheap skip for the frames that carry no error
_MAYBE_ERROR_BYTES = re.compile(rb"err|fail", re.IGNORECASE)


def _redact_error_strings(node, tainted: bool):
    """``node`` with its error text redacted: every string when ``tainted``, else only what sits under an
    ``*error``/``*errors`` key, or the message of a ``status: error`` object."""
    if isinstance(node, str):
        return redact_text(node) if tainted else node
    if isinstance(node, list):
        return [_redact_error_strings(item, tainted) for item in node]
    if not isinstance(node, dict):
        return node
    failed = any(node.get(k) in _FAILED_VALUES for k in _FAILED_KEYS)
    out = {}
    for key, value in node.items():
        mine = (
            tainted
            or str(key).lower().endswith(("error", "errors"))
            or (failed and key in _ERROR_PROSE_KEYS)
        )
        if mine and isinstance(value, str):
            # Read with its name, so `{"api_key": "..."}` echoed back is masked too.
            head = f"{key}: "
            masked = redact_text(head + value)
            out[key] = masked[len(head) :] if masked.startswith(head) else "[REDACTED]"
        else:
            out[key] = _redact_error_strings(value, mine)
    return out


def redact_stored(node, *, every_string: bool = False):
    """A payload about to be written to a database, redacted by the rule for a 2xx body."""
    return _redact_error_strings(node, every_string)


def _is_error_name(name: str) -> bool:
    return "error" in name or name.endswith("failed")


def redact_event(event: str, payload):
    """A Socket.IO payload with its error text redacted, by the rule for a 2xx body; an error-named
    event is redacted whole."""
    return _redact_error_strings(payload, _is_error_name(event.lower()))


def redact_frame(text: str, *, tainted: bool = False) -> str:
    """One websocket text frame or SSE data payload with its error text redacted. The same object when
    nothing changes."""
    if not tainted and not _MAYBE_ERROR.search(text):
        return text
    try:
        data = json.loads(text)
    except ValueError:
        return redact_text(text) if tainted else text
    cleaned = _redact_error_strings(data, tainted)
    return text if cleaned == data else json.dumps(cleaned)


_SSE_BOUNDARY = re.compile(r"(\r\n\r\n|\n\n|\r\r)")


def _redact_sse_event(block: str) -> str:
    lines = block.splitlines()
    name, data, at = "", [], None
    for i, line in enumerate(lines):
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if field == "event":
            name = value.lower()
        elif field == "data":
            at = i if at is None else at
            data.append(value)
    if at is None:
        return block
    payload = "\n".join(data)
    masked = redact_frame(payload, tainted=_is_error_name(name))
    if masked == payload:
        return block
    rest = [line for line in lines[at:] if line.partition(":")[0] != "data"]
    return "\n".join([*lines[:at], *(f"data: {part}" for part in masked.split("\n")), *rest])


def _redact_event_stream(chunks):
    """The stream event by event, holding back only the unfinished one (a client cannot act on it
    before its blank line anyway)."""
    held = ""
    for chunk in chunks:
        parts = _SSE_BOUNDARY.split(held + (chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else chunk))
        held = parts.pop()
        if parts:
            yield "".join(part if i % 2 else _redact_sse_event(part) for i, part in enumerate(parts))
    if held:
        yield _redact_sse_event(held)


def redact_error_response(response):
    """Flask ``after_request``: the one place error text in responses is redacted, so no route has to.

    Covers error statuses, JSON error fields of 2xx answers and event streams. Socket.IO events pass
    :func:`redact_event` (``extensions.py``) and the websocket proxy's frames :func:`redact_frame`.
    """
    failed = response.status_code >= 400
    if response.mimetype == "text/event-stream" and response.is_streamed:
        source = response.response
        close = getattr(source, "close", None)  # the follower's ticket and cleanup
        response.response = ClosingIterator(_redact_event_stream(source), [close] if close else [])
        return response
    if response.direct_passthrough or response.is_streamed or not (failed or response.is_json):
        return response
    body = response.get_data()
    if not failed and not _MAYBE_ERROR_BYTES.search(body):
        return response
    try:
        data = json.loads(body)
    except ValueError:
        if failed:
            text = body.decode("utf-8", "replace")
            masked = redact_text(text)
            if masked != text:
                response.set_data(masked)
        return response
    cleaned = _redact_error_strings(data, failed)
    if cleaned != data:
        response.set_data(json.dumps(cleaned))
    return response


def redact_uncaught_exceptions() -> None:
    """An uncaught exception is printed to stderr by the interpreter, past every log record."""

    def write(kind, value, tb) -> None:
        sys.stderr.write(redact_text("".join(traceback.format_exception(kind, value, tb))))

    sys.excepthook = write
    threading.excepthook = lambda args: write(args.exc_type, args.exc_value, args.exc_traceback)


class SensitiveDataFilter(logging.Filter):
    """Redact sensitive information from log records.

    The record is rendered first and redacted afterwards, which is the only
    order that is both correct and safe.

    Redacting the template and the arguments separately, as this used to, went
    wrong in three ways at once. Every argument was passed through ``str()``,
    so an argument feeding a ``%d`` or ``%.2f`` became text and the record
    could no longer be formatted: the operator was shown "Strategy module
    recovered %d run(s)", with no way to tell whether it recovered none or
    twelve. A mapping argument, the ``%(key)s`` form, was iterated as keys and
    replaced by a tuple of key names. And redacting the template could delete a
    placeholder along with the secret beside it, leaving more arguments than
    specifiers.

    Rendering first fixes all three: the arguments are still their own types
    when the message is built, so numbers format; the mapping form formats
    normally; and the redaction then runs over the finished text, which is
    where a secret ends up regardless of whether it arrived in the template or
    in an argument. Clearing ``args`` afterwards is what keeps the two in step,
    and is the same thing the JSON handler below already does.
    """

    def filter(self, record) -> bool:
        """Redact the record in place. Always returns True."""
        try:
            try:
                text = record.getMessage()
            except Exception:
                # Malformed format string or mismatched arguments. Fall back to
                # the raw template so the line is still emitted and still
                # redacted, rather than being dropped.
                text = str(record.msg)

            text = redact_text(text)

            # The traceback too. A secret raised inside an exception message,
            # or sitting in a frame's arguments, reaches every sink through
            # exc_info rather than through the message, and the message was the
            # only thing being redacted. Rendering it here and storing the
            # redacted form in exc_text is what the standard Formatter reads in
            # preference to formatting exc_info again.
            if record.exc_info and record.exc_info[0] is not None:
                record.exc_text = redact_text("".join(traceback.format_exception(*record.exc_info)))
            elif record.exc_text:
                record.exc_text = redact_text(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_text(record.stack_info)

            record.msg = text
            # Rendered, so there is nothing left to substitute. getMessage()
            # skips formatting entirely when args is falsy, which also means a
            # stray "%" surviving in the text cannot raise later.
            record.args = ()
        except Exception:
            # If filtering fails, don't block the log message
            pass

        return True


class ColoredFormatter(logging.Formatter):
    """Custom formatter that adds colors to log levels and components for console output."""

    def __init__(self, fmt=None, datefmt=None, enable_colors=True):
        super().__init__(fmt, datefmt)
        self.enable_colors = enable_colors and COLORAMA_AVAILABLE and self._supports_color()

    def _supports_color(self):
        """Check if the terminal supports color output."""
        # Check for FORCE_COLOR environment variable first
        force_color = os.environ.get("FORCE_COLOR", "").lower()
        if force_color in ["1", "true", "yes", "on"]:
            return True
        elif force_color in ["0", "false", "no", "off"]:
            return False

        # Check for NO_COLOR environment variable (standard)
        if os.environ.get("NO_COLOR"):
            return False

        # Check if we're in a terminal that supports colors
        if hasattr(sys.stdout, "isatty") and sys.stdout.isatty():
            # Check environment variables
            term = os.environ.get("TERM", "")
            if "color" in term.lower() or term in [
                "xterm",
                "xterm-256color",
                "screen",
                "screen-256color",
            ]:
                return True

            # Check for common CI environments that support colors
            ci_envs = ["GITHUB_ACTIONS", "GITLAB_CI", "JENKINS_URL", "BUILDKITE"]
            if any(env in os.environ for env in ci_envs):
                return True

        # For Windows Command Prompt or PowerShell, check if ANSI support is available
        if os.name == "nt":
            try:
                # Try to enable ANSI escape sequences on Windows
                import subprocess

                result = subprocess.run(
                    ["reg", "query", "HKCU\\Console", "/v", "VirtualTerminalLevel"],
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0 and "VirtualTerminalLevel" in result.stdout:
                    return True
            except Exception:
                pass

            # Check if running in Windows Terminal, VS Code, or similar
            wt_session = os.environ.get("WT_SESSION")
            vscode_term = os.environ.get("VSCODE_INJECTION")
            if wt_session or vscode_term:
                return True

        return False

    def format(self, record):
        if not self.enable_colors:
            return super().format(record)

        # Get the original formatted message
        # Wrap in try-except to handle format string mismatches from external libraries
        try:
            original_format = super().format(record)
        except (TypeError, ValueError):
            # Handle cases where external libraries (like hpack) pass wrong types
            # Example: hpack passes strings like '2' to %d format specifier
            # Fallback to basic formatting without the problematic args
            try:
                record.message = str(record.msg)  # Convert message to string
                record.args = None  # Clear args to avoid format issues
                original_format = super().format(record)
            except Exception:
                # Last resort: return raw message
                return f"[{record.levelname}] {record.msg}"

        # Apply colors to different components
        level_color = LOG_COLORS.get(record.levelname, "")
        reset = COMPONENT_COLORS.get("reset", "")
        timestamp_color = COMPONENT_COLORS.get("timestamp", "")
        module_color = COMPONENT_COLORS.get("module", "")

        # Parse the format to identify components
        # This assumes the default format: [timestamp] LEVEL in module: message
        if "[" in original_format and "]" in original_format:
            # Color the timestamp
            original_format = re.sub(r"(\[.*?\])", f"{timestamp_color}\\1{reset}", original_format)

        # Color the log level
        if record.levelname in original_format:
            original_format = original_format.replace(
                record.levelname, f"{level_color}{record.levelname}{reset}"
            )

        # Color the module name
        if hasattr(record, "module") and record.module in original_format:
            original_format = original_format.replace(
                f" in {record.module}:", f" in {module_color}{record.module}{reset}:"
            )

        return original_format


class JSONLineFormatter(logging.Formatter):
    """Formats every log record as a single-line JSON object.

    Used when LOG_FORMAT is set to the special value "json" (case-insensitive)
    instead of a printf-style format string. Plain `logging.Formatter` treats
    LOG_FORMAT as a %-style template, so passing it the literal string "json"
    raises `ValueError: Invalid format 'json' for '%' style` before any log
    record is ever emitted.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "message": record.getMessage(),
        }

        if record.exc_info and record.exc_info[0] is not None:
            # Redacted as JSONErrorFormatter does: this renders exc_info itself, never reading the exc_text the
            # SensitiveDataFilter prepared, so an api_key in an exception message went out in clear.
            entry["exception"] = [redact_text(line) for line in traceback.format_exception(*record.exc_info)]

        return json.dumps(entry, default=str)


class JSONErrorFormatter(logging.Formatter):
    """Formats ERROR+ records as single-line JSON for machine consumption.

    Output goes to log/errors.jsonl — one JSON object per line.
    Claude Code can read this file directly to diagnose issues.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "module": record.module,
            "file": f"{record.pathname}:{record.lineno}",
            "message": record.getMessage(),
        }

        # Capture full traceback if present
        if record.exc_info and record.exc_info[0] is not None:
            # Redacted here as well as in the filter: this handler renders
            # exc_info itself rather than reading the exc_text the filter
            # prepared, and log/errors.jsonl is the first place CLAUDE.md tells
            # anyone to look when debugging.
            entry["exception"] = [
                redact_text(line) for line in traceback.format_exception(*record.exc_info)
            ]

        # Capture Flask request context if available
        try:
            from flask import has_request_context, request

            if has_request_context():
                entry["request"] = {
                    "method": request.method,
                    "path": redact_url_credentials(request.path),
                    "ip": request.remote_addr,
                }
        except Exception:
            pass

        return json.dumps(entry, default=str)


#: ``extra={DIAGNOSTICS: True}`` on a WARNING record sends it to log/errors.jsonl, which
#: Admin, Diagnostics reads; every other record needs ERROR to get there. Device sign-in
#: marks its approvals, reuse detections and sign-outs this way: its design relies on them
#: showing on Diagnostics in place of alerts.
DIAGNOSTICS = "openalgo_diagnostics"


class DiagnosticsLevelFilter(logging.Filter):
    """ERROR and above, plus WARNING records marked with :data:`DIAGNOSTICS`."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            return True
        return record.levelno >= logging.WARNING and getattr(record, DIAGNOSTICS, False) is True


def errors_jsonl_handler(path, sensitive_filter=None) -> logging.Handler:
    """The handler that writes log/errors.jsonl: JSON lines, redacted, ERROR+ and marked WARNING."""
    handler = logging.FileHandler(filename=str(path), encoding="utf-8")
    handler.setLevel(logging.WARNING)
    handler.addFilter(DiagnosticsLevelFilter())
    handler.setFormatter(JSONErrorFormatter())
    handler.addFilter(sensitive_filter if sensitive_filter is not None else SensitiveDataFilter())
    return handler


def cleanup_old_logs(log_dir: Path, retention_days: int):
    """Remove log files older than retention_days."""
    if not log_dir.exists():
        return

    cutoff_date = datetime.now() - timedelta(days=retention_days)

    for log_file in log_dir.glob("*.log*"):
        try:
            # Get file modification time
            file_mtime = datetime.fromtimestamp(log_file.stat().st_mtime)
            if file_mtime < cutoff_date:
                log_file.unlink()
        except Exception:
            # Skip files that can't be processed
            pass


def setup_logging():
    """Initialize the logging configuration from environment variables."""
    redact_uncaught_exceptions()
    # Get configuration from environment
    log_to_file = os.getenv("LOG_TO_FILE", "False").lower() == "true"
    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    log_dir = os.getenv("LOG_DIR", "log")
    log_format = os.getenv("LOG_FORMAT", "[%(asctime)s] %(levelname)s in %(module)s: %(message)s")
    log_retention = int(os.getenv("LOG_RETENTION", "14"))
    log_colors = os.getenv("LOG_COLORS", "True").lower() == "true"

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(getattr(logging, log_level, logging.INFO))

    # Remove existing handlers
    root_logger.handlers = []

    # Create formatters
    if log_format.strip().lower() == "json":
        # "json" is a recognized alias, not a %-style template: plain
        # logging.Formatter would raise ValueError('Invalid format ...')
        # trying to parse it as one.
        console_formatter = JSONLineFormatter()
        file_formatter = JSONLineFormatter()
    else:
        # Colored formatter for console (if colors are enabled)
        console_formatter = ColoredFormatter(log_format, enable_colors=log_colors)
        # Regular formatter for file output (no colors)
        file_formatter = logging.Formatter(log_format)

    # Add sensitive data filter
    sensitive_filter = SensitiveDataFilter()

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(console_formatter)
    console_handler.addFilter(sensitive_filter)
    root_logger.addHandler(console_handler)

    # File handler (if enabled)
    if log_to_file:
        log_path = Path(log_dir)
        log_path.mkdir(exist_ok=True)

        # Clean up old logs
        cleanup_old_logs(log_path, log_retention)

        # Create file handler with daily rotation
        log_file = log_path / f"openalgo_{datetime.now().strftime('%Y-%m-%d')}.log"
        file_handler = TimedRotatingFileHandler(
            filename=str(log_file),
            when="midnight",
            interval=1,
            backupCount=log_retention,
            encoding="utf-8",
        )
        file_handler.setFormatter(file_formatter)
        file_handler.addFilter(sensitive_filter)
        root_logger.addHandler(file_handler)

    # JSON error log — always active, captures ERROR+ (and WARNING lines marked for
    # Diagnostics) to log/errors.jsonl
    # Truncate to last 1000 entries on startup to prevent unbounded growth
    errors_dir = Path(log_dir)
    errors_dir.mkdir(exist_ok=True)
    errors_file = errors_dir / "errors.jsonl"
    try:
        if errors_file.exists() and errors_file.stat().st_size > 0:
            lines = errors_file.read_text(encoding="utf-8").splitlines()
            if len(lines) > 1000:
                errors_file.write_text("\n".join(lines[-1000:]) + "\n", encoding="utf-8")
    except Exception:
        pass
    json_handler = errors_jsonl_handler(errors_file, sensitive_filter)
    root_logger.addHandler(json_handler)

    # Suppress noisy third-party loggers
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    # Add Werkzeug error filter to suppress known development server errors
    werkzeug_error_filter = WerkzeugErrorFilter()
    logging.getLogger("werkzeug").addFilter(werkzeug_error_filter)
    logging.getLogger("werkzeug._internal").addFilter(werkzeug_error_filter)
    # Flask uses _internal logger for werkzeug errors
    internal_logger = logging.getLogger("_internal")
    internal_logger.addFilter(werkzeug_error_filter)
    # Suppress noisy WebSocket handshake errors (short-lived connections)
    ws_handshake_filter = WebSocketHandshakeFilter()
    logging.getLogger("websockets").addFilter(ws_handshake_filter)
    logging.getLogger("websockets.server").addFilter(ws_handshake_filter)
    logging.getLogger("server").addFilter(ws_handshake_filter)
    # Suppress hpack DEBUG logs - they have format string bugs and are not useful
    logging.getLogger("hpack.hpack").setLevel(logging.INFO)
    logging.getLogger("hpack").setLevel(logging.INFO)
    # Suppress APScheduler verbose logs
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.scheduler").setLevel(logging.WARNING)
    logging.getLogger("apscheduler.executors").setLevel(logging.WARNING)
    # Suppress websockets library logs
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("websockets.server").setLevel(logging.WARNING)
    # Suppress telegram-bot library logs
    logging.getLogger("telegram").setLevel(logging.WARNING)
    logging.getLogger("telegram.ext").setLevel(logging.WARNING)


def highlight_url(url: str, text: str = None) -> str:
    """
    Create a highlighted URL string with bright colors and styling.

    Args:
        url: The URL to highlight
        text: Optional text to display instead of the URL

    Returns:
        Formatted string with colors (if available) or plain text
    """
    if not COLORAMA_AVAILABLE:
        return text or url

    # Check if colors are enabled
    log_colors = os.getenv("LOG_COLORS", "True").lower() == "true"
    force_color = os.getenv("FORCE_COLOR", "").lower() in ["1", "true", "yes", "on"]

    if not log_colors and not force_color:
        return text or url

    # Create bright, attention-grabbing formatting
    bright_cyan = Fore.CYAN + Style.BRIGHT
    bright_white = Fore.WHITE + Style.BRIGHT
    reset = Style.RESET_ALL

    # Format: [bright_white]text[reset] -> [bright_cyan]url[reset]
    if text and text != url:
        return f"{bright_white}{text}{reset} -> {bright_cyan}{url}{reset}"
    else:
        return f"{bright_cyan}{url}{reset}"


def log_startup_banner(
    logger_instance, title: str, url: str, separator_char: str = "=", width: int = 60
):
    """
    Log a highlighted startup banner with URL.

    Args:
        logger_instance: Logger instance to use
        title: Main title text
        url: URL to highlight
        separator_char: Character for separator lines
        width: Width of the banner
    """
    if not COLORAMA_AVAILABLE:
        # Fallback without colors
        logger_instance.info(separator_char * width)
        logger_instance.info(title)
        logger_instance.info(f"Access the application at: {url}")
        logger_instance.info(separator_char * width)
        return

    # Check if colors are enabled
    log_colors = os.getenv("LOG_COLORS", "True").lower() == "true"
    force_color = os.getenv("FORCE_COLOR", "").lower() in ["1", "true", "yes", "on"]

    if not log_colors and not force_color:
        # Fallback without colors
        logger_instance.info(separator_char * width)
        logger_instance.info(title)
        logger_instance.info(f"Access the application at: {url}")
        logger_instance.info(separator_char * width)
        return

    # Create colorful banner
    bright_green = Fore.GREEN + Style.BRIGHT
    bright_yellow = Fore.YELLOW + Style.BRIGHT
    bright_cyan = Fore.CYAN + Style.BRIGHT
    reset = Style.RESET_ALL

    # Log colored banner
    separator_line = f"{bright_yellow}{separator_char * width}{reset}"
    title_line = f"{bright_green}{title}{reset}"
    url_line = f"Access the application at: {bright_cyan}{url}{reset}"

    logger_instance.info(separator_line)
    logger_instance.info(title_line)
    logger_instance.info(url_line)
    logger_instance.info(separator_line)


def get_logger(name: str) -> logging.Logger:
    """
    Get a logger instance for a module.

    Args:
        name: Module name (typically __name__)

    Returns:
        Logger instance configured with the module name and color support

    Environment Variables:
        LOG_COLORS: Enable/disable colored console output (default: True)
        LOG_LEVEL: Set logging level (default: INFO)
        LOG_TO_FILE: Enable file logging (default: False)
        LOG_DIR: Directory for log files (default: log)
        LOG_FORMAT: Custom %-style log format string, or the literal value
            "json" to emit single-line JSON log records instead
        LOG_RETENTION: Days to retain log files (default: 14)
    """
    return logging.getLogger(name)


# The mcp SDK's streamable-HTTP client logs a server's 501 to its session DELETE (NSE's
# MCP servers answer it that way) as an error with a traceback. OpenAlgo's own MCP client
# never sends that DELETE; this keeps the noise out should the SDK client ever be loaded.
logging.getLogger("mcp.client.streamable_http").setLevel(logging.ERROR)

# Initialize logging on import — but never in a process running pytest. setup_logging()
# reconfigures the process-wide root logger (level + a full `root_logger.handlers = []` wipe),
# which is correct for openalgo running as the real Flask app but is destructive when this
# module is merely imported as a dependency during a test run: it silently discards pytest's
# own LogCaptureHandler and raises the root logger to INFO, letting normally-filtered
# INFO-level logging (e.g. httpx2's request-logging line inside starlette's TestClient)
# actually execute deep inside an unrelated test. Asked of sys.modules, not PYTEST_VERSION:
# a process a test starts (an eval run, its workers) inherits the variable but is not pytest,
# and without the handlers it has no redacting console and no errors.jsonl.
if "pytest" not in sys.modules:
    setup_logging()
