"""/telegram/notify with needs_you raises the Needs you alert (Trade D700). Nothing is sent."""

from types import SimpleNamespace

import pytest
from flask import Flask

from restx_api import telegram_bot as api


@pytest.fixture
def raised(monkeypatch):
    events = []
    monkeypatch.setattr(api.bus, "publish", events.append)
    return events


def _call(monkeypatch, ready):
    channel = SimpleNamespace(status=lambda: SimpleNamespace(ready=ready))
    monkeypatch.setattr(api, "receivers", lambda *_a: [channel])
    with Flask(__name__).app_context():
        return api._needs_you("trader", "aa_1 holds a position").status_code


def test_a_ready_channel_gets_the_event(monkeypatch, raised):
    assert _call(monkeypatch, True) == 200
    assert [(e.username, e.origin, e.text) for e in raised] == [("trader", "trade", "aa_1 holds a position")]


def test_no_ready_channel_is_refused_so_the_caller_retries(monkeypatch, raised):
    assert _call(monkeypatch, False) == 409
    assert raised == []
