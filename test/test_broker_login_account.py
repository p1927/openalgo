"""Fork (Trade D763): these brokers' logins name the account, so another one is told apart."""

import importlib

import httpx
import pytest
from flask import Flask, g

from utils import auth_utils
from utils.broker_switch import name_login_account


@pytest.fixture
def app():
    app = Flask(__name__)
    app.secret_key = "test"
    return app


@pytest.mark.parametrize(
    "broker,body",
    [
        ("zerodha", {"data": {"access_token": "t", "user_id": "AB1234"}}),
        ("upstox", {"access_token": "t", "user_id": "AB1234"}),
        ("flattrade", {"stat": "Ok", "token": "t"}),
        ("shoonya", {"stat": "Ok", "access_token": "t"}),
        ("zebu", {"stat": "Ok", "access_token": "t"}),
        ("tradesmart", {"stat": "Ok", "access_token": "t", "actid": "AB1234"}),
    ],
)
def test_the_login_names_its_account(app, monkeypatch, broker, body):
    monkeypatch.setenv("BROKER_API_KEY", "AB1234:::key")
    monkeypatch.setenv("BROKER_API_SECRET", "secret")
    monkeypatch.setenv("REDIRECT_URL", "http://127.0.0.1:5000/x/callback")
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _self, request: httpx.Response(200, json=body, request=request),
    )
    plugin = importlib.import_module(f"broker.{broker}.api.auth_api")
    with app.test_request_context("/"):
        token = plugin.authenticate_broker("code")[0]
        assert token
        assert g.broker_login_account == "AB1234"


def test_the_named_account_is_checked_before_the_login_is_stored(app, monkeypatch):
    seen = []

    def refuse(_username, _broker, account=None):
        seen.append(account)
        return "login_failed", "no"

    monkeypatch.setattr(auth_utils, "_commit_refusal", refuse)
    monkeypatch.setattr(auth_utils, "_refused_login", lambda refused, broker: refused)
    with app.test_request_context("/"):
        name_login_account("AB1234")
        auth_utils.handle_auth_success("t", "trader", "zerodha")
    assert seen == ["AB1234"]


def test_naming_an_account_outside_a_request_does_nothing():
    name_login_account("AB1234")
