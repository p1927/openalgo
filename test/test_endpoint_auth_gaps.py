"""Fork: endpoints that gave a secret or account data to somebody who was not signed in here."""

import os
import sys
from datetime import datetime, timedelta

import pytest
import pytz
from flask import Flask

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import blueprints.auth as auth_module  # noqa: E402
import blueprints.websocket_example as ws_module  # noqa: E402
import database.auth_db as auth_db  # noqa: E402
from utils.url_redaction import redact_url_credentials  # noqa: E402


@pytest.fixture()
def client():
    app = Flask(__name__)
    app.secret_key = "test-secret-" * 4
    app.register_blueprint(auth_module.auth_bp)
    return app.test_client()


# --- dev autofill: the login password goes only to a browser on this machine -------------


def _autofill(client, host, headers=None):
    return client.get(
        "/auth/dev-autofill-credentials",
        base_url=f"http://{host}",
        headers=headers or {},
        environ_base={"REMOTE_ADDR": "127.0.0.1"},
    ).get_json()


@pytest.fixture()
def autofill_env(monkeypatch):
    monkeypatch.setenv("OPENALGO_USERNAME", "trader")
    monkeypatch.setenv("OPENALGO_PASSWORD", "hunter2-Secret")
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)


@pytest.mark.parametrize("host", ["localhost:5001", "127.0.0.1:8080", "[::1]:5001", "LocalHost"])
def test_autofill_answers_a_loopback_page(client, autofill_env, host):
    assert _autofill(client, host)["password"] == "hunter2-Secret"


def test_autofill_answers_through_the_local_gateway(client, autofill_env):
    reply = _autofill(client, "127.0.0.1:8080", {"X-Forwarded-For": "127.0.0.1"})
    assert reply["available"] is True


@pytest.mark.parametrize(
    "host, headers",
    [
        # A tunnel on this machine (ngrok, for TradingView) connects from 127.0.0.1.
        ("trader.ngrok-free.app", {"X-Forwarded-For": "203.0.113.9"}),
        ("trader.ngrok-free.app", {}),
        # A tunnel that rewrites Host still names the caller.
        ("localhost:5001", {"X-Forwarded-For": "203.0.113.9"}),
        ("localhost:5001", {"X-Forwarded-For": "127.0.0.1, 203.0.113.9"}),
        # DNS rebinding: a web page whose name now resolves to 127.0.0.1.
        ("attacker.example:5001", {}),
    ],
)
def test_autofill_refuses_anybody_else(client, autofill_env, host, headers):
    reply = _autofill(client, host, headers)
    assert reply == {"status": "success", "available": False}


# --- a cookie from before the daily rollover ----------------------------------------------


def _signed_in(client, age):
    with client.session_transaction() as sess:
        sess["user"] = "trader"
        sess["logged_in"] = True
        sess["broker"] = "zerodha"
        sess["login_time"] = (datetime.now(pytz.timezone("Asia/Kolkata")) - age).isoformat()


@pytest.fixture()
def account(monkeypatch):
    monkeypatch.setattr(auth_db, "get_auth_token", lambda user: "broker-token")
    monkeypatch.setattr(auth_db, "get_api_key_for_tradingview", lambda user: "live-api-key")
    monkeypatch.setattr(auth_db, "get_active_sessions", lambda user: [])
    monkeypatch.setattr(auth_module, "_touch_session_heartbeat", lambda: None)
    monkeypatch.setattr("utils.session.is_session_expiry_disabled", lambda: False)
    monkeypatch.setattr("utils.session.sign_in_revoked", lambda: False)


def test_session_status_gives_the_api_key_to_a_current_sign_in(client, account):
    _signed_in(client, timedelta(0))
    assert client.get("/auth/session-status").get_json()["api_key"] == "live-api-key"


def test_session_status_keeps_the_api_key_from_a_rolled_over_cookie(client, account):
    _signed_in(client, timedelta(days=3))
    reply = client.get("/auth/session-status")
    assert "live-api-key" not in reply.get_data(as_text=True)


@pytest.mark.parametrize("handler", ["handle_get_ltp", "handle_get_quote", "handle_get_depth"])
def test_market_socket_reads_refuse_a_rolled_over_sign_in(monkeypatch, account, handler):
    sent = []
    monkeypatch.setattr(ws_module, "emit", lambda event, payload: sent.append(event))
    monkeypatch.setattr(
        ws_module, "get_market_data_service", lambda: pytest.fail("market data was read")
    )
    app = Flask(__name__)
    app.secret_key = "test-secret-" * 4
    with app.test_request_context("/"):
        from flask import session

        session["user"] = "trader"
        session["logged_in"] = True
        session["login_time"] = (datetime.now(pytz.UTC) - timedelta(days=3)).isoformat()
        getattr(ws_module, handler)({"symbol": "NIFTY", "exchange": "NSE_INDEX"})
    assert sent == ["error"]


# --- the password-reset link ---------------------------------------------------------------


def test_reset_link_token_is_masked_in_a_logged_path():
    token = "Zm9vYmFyYmF6cXV4Zm9vYmFyYmF6cXV4Zm9vYmFyYmE"
    for line in (
        f"/auth/reset-password-email/{token}",
        f'"GET /auth/reset-password-email/{token} HTTP/1.1" 302 -',
    ):
        assert token not in redact_url_credentials(line)
