"""`telegram/notify` with ``check`` says whether a Needs you alert would be delivered, and raises none."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from flask import Flask

import restx_api.telegram_bot as api
from limiter import limiter


@pytest.mark.parametrize(("ready", "status"), [(True, 200), (False, 409)])
def test_the_check_answers_and_sends_nothing(monkeypatch, ready, status):
    channel = SimpleNamespace(status=lambda: SimpleNamespace(ready=ready))
    monkeypatch.setattr(api, "receivers", lambda *a: [channel])
    monkeypatch.setattr(api, "verify_api_key", lambda key: "trader")
    published: list = []
    monkeypatch.setattr(api.bus, "publish", published.append)
    app = Flask(__name__)
    app.config["RATELIMIT_ENABLED"] = False
    limiter.init_app(app)

    with app.test_request_context(method="POST", json={"apikey": "k", "needs_you": True, "check": True}):
        response = api.SendNotification().post()

    assert response.status_code == status and published == []
