"""Under a replay, "this week" and the portfolio's "now" are the simulator's, not the machine's."""

from datetime import UTC, datetime

import pytest
from flask import Flask

import blueprints.strategy_portfolio as portfolio
import broker.stock_simulator.api.expiry_reference as expiry_reference
import utils.session as session_utils
from services.agent.tools.option_viz import within_this_week

REPLAYED = datetime(2026, 9, 21, 11, 0, tzinfo=UTC)  # a Monday


@pytest.fixture(autouse=True)
def replay(monkeypatch):
    monkeypatch.setattr(expiry_reference, "replay_now", lambda api_key=None: REPLAYED)


def test_within_this_week_is_the_replayed_week():
    assert within_this_week("22SEP26") is True
    assert within_this_week("29SEP26") is False


def test_portfolio_list_says_the_replayed_instant(monkeypatch):
    monkeypatch.setattr(session_utils, "is_session_valid", lambda: True)
    monkeypatch.setattr(portfolio, "list_portfolio", lambda watchlist: [])
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test", RATELIMIT_ENABLED=False)
    portfolio.limiter.init_app(app)
    app.register_blueprint(portfolio.strategy_portfolio_bp)

    body = app.test_client().get("/api/strategy-portfolio").get_json()

    assert body["server_ts"] == int(REPLAYED.timestamp())
