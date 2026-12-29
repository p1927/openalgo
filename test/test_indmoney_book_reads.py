"""A trade book or holdings read that failed never reads as empty."""

import pytest

from broker.indmoney.api import order_api
from utils.mpp_slab import calculate_protected_price

FAILURES = [
    {"status": "error", "message": "HTTP 500: boom"},
    {"status": "failure", "error": {"msg": "token expired"}},
    {"unexpected": "shape"},
]


def _answer(monkeypatch, response):
    def fake(endpoint, auth, method="GET", payload="", params=None):
        return response

    monkeypatch.setattr(order_api, "get_api_response", fake)


@pytest.mark.parametrize("response", FAILURES)
@pytest.mark.parametrize("read", [order_api.get_trade_book, order_api.get_holdings])
def test_failed_read_is_an_error(monkeypatch, read, response):
    _answer(monkeypatch, response)
    assert read("token")["status"] == "error"


@pytest.mark.parametrize("response", [None, [], {"status": "failure", "message": "No data"}])
@pytest.mark.parametrize("read", [order_api.get_trade_book, order_api.get_holdings])
def test_empty_book_is_empty(monkeypatch, read, response):
    _answer(monkeypatch, response)
    assert read("token") == []


@pytest.mark.parametrize(
    "module, name, read",
    [
        ("services.tradebook_service", "get_tradebook_with_auth", "get_trade_book"),
        ("services.holdings_service", "get_holdings_with_auth", "get_holdings"),
    ],
)
def test_service_reports_status_failure(monkeypatch, module, name, read):
    import importlib

    importlib.import_module("restx_api")
    service = importlib.import_module(module)
    monkeypatch.setattr("database.settings_db.get_analyze_mode", lambda: False)
    funcs = {read: lambda auth: {"status": "failure", "error": {"msg": "token expired"}}}
    monkeypatch.setattr(service, "import_broker_module", lambda broker: funcs)
    ok, body, status = getattr(service, name)("token", "indmoney")
    assert (ok, status, body["message"]) == (False, 500, "token expired")


@pytest.mark.parametrize(
    "ltp, tick, buy, sell",
    [
        (10.0, 0.05, 10.05, 9.95),  # 0.1% is a fifth of a tick
        (0.05, 0.05, 0.1, 0.05),  # never below one tick
        (100.0, 0.05, 100.1, 99.9),  # already on a tick: no extra tick
    ],
)
def test_protected_price_rounds_away_from_the_ltp(ltp, tick, buy, sell):
    kwargs = {"instrument_type": "CE", "tick_size": tick, "custom_percentage": 0.1}
    assert calculate_protected_price(ltp, "BUY", **kwargs) == buy
    assert calculate_protected_price(ltp, "SELL", **kwargs) == sell
