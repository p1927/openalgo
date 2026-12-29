"""Server-side paper lock (fork sidecar; Trade backlog 2026-12-29-live-order-paper-lock-gaps).

While ``OPENALGO_PAPER_MODE`` is on, this server sends no order that opens or grows a live
position. The check wraps the send functions of every broker plugin as it is imported
(``broker/__init__.py``), so it covers every caller - services, blueprints, the strategy module's
``force_live`` path - and it runs at the moment of sending, so an Analyze toggle in between cannot
get past it.

Exits stay possible:
- ``close_all_positions`` and a smart order to size 0 with quantity 0 are closes by construction;
- any other order (or modify, or GTT) passes only if the broker shows a position, or a CNC
  holding, on the opposite side at least as large. Positions that cannot be read refuse.
- cancels are never touched.

Switching to LIVE is refused too, unless the broker shows an open position: an operator in Analyze
mode needs live mode to close it, and live mode is reduce-only here.

ponytail: resting exit orders are not subtracted, so two of them could each pass and together
overshoot the position; subtract the open order book if that ever matters.
"""

from __future__ import annotations

import functools
import importlib.abc
import importlib.machinery
import json
import os
import re
import sys
import threading
from contextvars import ContextVar

from utils.logging import get_logger

logger = get_logger(__name__)

# Simulated venues: nothing sent to them is real money (D134, D123).
_SIMULATED_BROKERS = frozenset({"stock_simulator", "dhan_sandbox"})
_ORDER_MODULE = re.compile(r"^broker\.(\w+)\.api\.(order_api|gtt_api)$")

ORDER_REFUSED = (
    "Paper lock is on (OPENALGO_PAPER_MODE): live orders are refused; only orders that reduce an "
    "open position are sent. Use Analyzer mode, or set OPENALGO_PAPER_MODE=false and restart."
)
TOGGLE_REFUSED = (
    "Paper lock is on (OPENALGO_PAPER_MODE): switching to LIVE is refused. "
    "Set OPENALGO_PAPER_MODE=false and restart to trade live."
)

_exiting: ContextVar[bool] = ContextVar("paper_lock_exiting", default=False)
_send_lock = threading.RLock()


class PaperLockError(RuntimeError):
    status_code = 403


def paper_lock_on() -> bool:
    # Vendored copy of trade_integrations.execution.default_profile.paper_mode_value_enabled
    # (OpenAlgo's venv cannot import trade_integrations): on unless the value says off.
    value = os.getenv("OPENALGO_PAPER_MODE", "true")
    return value.strip().lower() not in ("0", "false", "no", "off")


def _number(value) -> float:
    return float(str(value).replace(",", "") or 0)


def _net_quantity(broker: str, auth: str, symbol: str, exchange: str, product: str) -> float:
    """Signed open quantity in OpenAlgo terms. Raises when the broker cannot say."""
    from services.positionbook_service import get_positionbook_with_auth

    ok, response, _ = get_positionbook_with_auth(auth, broker)
    if not ok:
        raise RuntimeError(response.get("message", "positions unreadable"))
    rows = list(response["data"])
    if product == "CNC":  # delivered shares leave the positions and live in holdings
        from services.holdings_service import get_holdings_with_auth

        ok, response, _ = get_holdings_with_auth(auth, broker)
        if not ok:
            raise RuntimeError(response.get("message", "holdings unreadable"))
        rows += [{**row, "product": "CNC"} for row in response["data"]["holdings"]]
    return sum(
        _number(row.get("quantity", 0))
        for row in rows
        if (row.get("symbol"), row.get("exchange"), row.get("product"))
        == (symbol, exchange, product)
    )


def _reduces(broker: str, data: dict, auth: str) -> bool:
    try:
        action = str(data.get("action", "")).upper()
        quantity = _number(data["quantity"])
        net = _net_quantity(
            broker,
            auth,
            data["symbol"],
            data["exchange"],
            str(data.get("product") or data.get("product_type") or "").upper(),
        )
    except Exception:
        logger.exception("Paper lock: could not verify the position; order refused")
        return False
    closable = -net if action == "BUY" else net if action == "SELL" else 0
    return 0 < quantity <= closable


def _may_send(broker: str, data: dict, auth: str) -> bool:
    if not paper_lock_on() or _exiting.get():
        return True
    if broker == "alpaca":  # its own paper venue: the same module serves paper and live
        from broker.alpaca.api.baseurl import is_paper_mode

        if is_paper_mode():
            return True
    return _reduces(broker, data, auth)


class _Refused:
    status = status_code = 403
    text = json.dumps({"status": "error", "message": ORDER_REFUSED})


def _error() -> dict:
    return {"status": "error", "message": ORDER_REFUSED}


# send function name -> the refusal, in that function's own return shape
_GUARDED = {
    "place_order_api": lambda: (_Refused(), _error(), None),
    "place_bracket_order_api": lambda: (_Refused(), _error(), None),
    "place_gtt_order": lambda: (_Refused(), _error(), None),
    "modify_order": lambda: (_error(), 403),
    "modify_gtt_order": lambda: (_error(), 403),
}


def _guard_send(broker, send, refusal):
    @functools.wraps(send)
    def guarded(data, auth, *args, **kwargs):
        if not paper_lock_on():
            return send(data, auth, *args, **kwargs)
        with _send_lock:
            if not _may_send(broker, data, auth):
                logger.warning(
                    "Paper lock refused %s on %s: %s %s %s",
                    send.__name__,
                    broker,
                    data.get("action"),
                    data.get("quantity"),
                    data.get("symbol"),
                )
                return refusal()
            return send(data, auth, *args, **kwargs)

    return guarded


def _mark_exit(function, is_exit):
    @functools.wraps(function)
    def marked(*args, **kwargs):
        if not is_exit(*args, **kwargs):
            return function(*args, **kwargs)
        token = _exiting.set(True)
        try:
            return function(*args, **kwargs)
        finally:
            _exiting.reset(token)

    return marked


def _is_flatten(data, *args, **kwargs) -> bool:
    try:  # size 0 with quantity 0 can only close; with a quantity and no position it opens one
        return _number(data["position_size"]) == 0 and _number(data.get("quantity", 0)) == 0
    except (KeyError, TypeError, ValueError):
        return False


def guard_module(module, broker: str) -> None:
    if broker in _SIMULATED_BROKERS:
        return
    for name, refusal in _GUARDED.items():
        if hasattr(module, name):
            setattr(module, name, _guard_send(broker, getattr(module, name), refusal))
    if hasattr(module, "close_all_positions"):
        module.close_all_positions = _mark_exit(module.close_all_positions, lambda *a, **k: True)
    if hasattr(module, "place_smartorder_api"):
        module.place_smartorder_api = _mark_exit(module.place_smartorder_api, _is_flatten)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        match = _ORDER_MODULE.match(fullname)
        if not match:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if spec is None or spec.loader is None:
            return None
        execute = spec.loader.exec_module

        def exec_module(module):
            execute(module)
            guard_module(module, match.group(1))

        spec.loader.exec_module = exec_module
        return spec


def install() -> None:
    if not any(isinstance(finder, _Finder) for finder in sys.meta_path):
        sys.meta_path.insert(0, _Finder())


def _has_open_position() -> bool:
    try:
        from database.auth_db import Auth, get_auth_token
        from services.positionbook_service import get_positionbook_with_auth

        for row in Auth.query.filter_by(is_revoked=False).all():
            ok, response, _ = get_positionbook_with_auth(get_auth_token(row.name), row.broker)
            if ok and any(_number(p.get("quantity", 0)) != 0 for p in response["data"]):
                return True
    except Exception:
        logger.exception("Paper lock: could not read positions; LIVE switch stays refused")
    return False


def refuse_live_toggle(analyze_mode: bool) -> None:
    """Raise when a switch to LIVE is not allowed."""
    if not analyze_mode and paper_lock_on() and not _has_open_position():
        raise PaperLockError(TOGGLE_REFUSED)
