"""Refuse a foreign Host header on a loopback-bound listener (DNS rebinding).

The allow-list is the Trade monorepo's one (``integrations/trade_integrations/host_allow.py``), loaded by
path so the package's own import side effects never run here. The gate is off where it cannot know the
names in use: a standalone checkout (no such file), a non-loopback bind (LAN, Docker, a public server)
and ``NGROK_ALLOW=TRUE`` (ngrok can hand out a random name). On a loopback bind the hosts of
HOST_SERVER, MCP_LOOPBACK_URL, REDIRECT_URL and WEBSOCKET_URL are allowed; any other proxy or tunnel
name goes in TRADE_ALLOWED_HOSTS.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

from utils.logging import get_logger

logger = get_logger(__name__)

RULE_FILE = Path(__file__).resolve().parents[2] / "integrations" / "trade_integrations" / "host_allow.py"
CONFIGURED = ("HOST_SERVER", "MCP_LOOPBACK_URL", "REDIRECT_URL", "WEBSOCKET_URL")


def refusal(host: str | None) -> str:
    return f"host header refused: {host!r} is not allowed; set HOST_SERVER to this address or add the name to TRADE_ALLOWED_HOSTS"


def _load_rule():
    if not RULE_FILE.is_file():
        return None
    spec = importlib.util.spec_from_file_location("trade_host_allow", RULE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.listener_host_allowed


_rule = _load_rule()


def host_refused(host: str | None, bind: str) -> bool:
    """True when this Host header must be refused on a listener bound to ``bind``. No header passes:
    a browser always sends one."""
    if _rule is None or not host or bind.strip() not in ("127.0.0.1", "localhost", "::1"):
        return False
    if os.getenv("NGROK_ALLOW", "FALSE").strip().upper() == "TRUE":
        return False
    if _rule(host, tuple(os.getenv(name, "") for name in CONFIGURED)):
        return False
    logger.warning(refusal(host))
    return True


def host_gate_wsgi(wsgi_app):
    """WSGI wrapper for the web app; wraps Socket.IO too when applied after ``socketio.init_app``."""

    def gated(environ, start_response):
        if host_refused(environ.get("HTTP_HOST"), os.getenv("FLASK_HOST_IP", "127.0.0.1")):
            start_response("403 Forbidden", [("Content-Type", "text/plain")])
            return [refusal(environ.get("HTTP_HOST")).encode()]
        return wsgi_app(environ, start_response)

    return gated
