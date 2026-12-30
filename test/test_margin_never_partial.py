"""A basket margin is for every position asked, or it is an error: never a part sum or a 0 for a figure not given."""

import os
import sys
from types import SimpleNamespace

import pytest

os.environ.setdefault("API_KEY_PEPPER", "test-pepper-value-at-least-32-chars")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import broker.indmoney.api.margin_api as indmoney_api  # noqa: E402
import services.margin_service as service  # noqa: E402
from broker.dhan.api.margin_api import parse_basket_margin_response  # noqa: E402
from broker.dhan.mapping.margin_data import parse_margin_response  # noqa: E402
from broker.indmoney.mapping.margin_data import parse_margin_response as indmoney_parse  # noqa: E402
from broker.zerodha.mapping.margin_data import parse_margin_response as zerodha_parse  # noqa: E402

LEG = {"symbol": "NIFTY30DEC2726000CE", "exchange": "NFO", "action": "SELL", "quantity": "65",
       "product": "NRML", "pricetype": "MARKET"}


@pytest.fixture
def broker(monkeypatch):
    """A broker module that answers ``answer`` and records what it was asked."""
    asked = []
    state = {"answer": {"status": "success", "data": {"total_margin_required": 100.0}}}

    def calculate_margin_api(positions, auth):
        asked.append(positions)
        return SimpleNamespace(status_code=200), state["answer"]

    monkeypatch.setattr(service, "executor", SimpleNamespace(submit=lambda *a, **k: None))
    monkeypatch.setattr(service, "import_broker_module", lambda name: SimpleNamespace(calculate_margin_api=calculate_margin_api))
    monkeypatch.setattr(service, "get_symbol_info", lambda s, e: None if s == "NOSUCH" else object())
    return SimpleNamespace(asked=asked, state=state)


def test_a_position_the_master_contract_does_not_know_refuses_the_basket(broker):
    ok, body, status = service.calculate_margin_with_auth([LEG, {**LEG, "symbol": "NOSUCH"}], "t", "angel", {})

    assert (ok, status) == (False, 400)
    assert "NOSUCH" in body["message"]
    assert broker.asked == []


@pytest.mark.parametrize("total", [None, "", "n/a", float("nan"), -1.0])
def test_a_success_with_no_usable_total_is_an_error(broker, total):
    broker.state["answer"] = {"status": "success", "data": {"total_margin_required": total}}

    ok, body, status = service.calculate_margin_with_auth([LEG], "t", "angel", {})

    assert (ok, status) == (False, 502)
    assert body["status"] == "error"


def test_a_usable_total_passes_through(broker):
    ok, body, status = service.calculate_margin_with_auth([LEG], "t", "angel", {})

    assert ok and body["data"]["total_margin_required"] == 100.0


@pytest.mark.parametrize(
    ("parse", "answer"),
    [
        (zerodha_parse, {"status": "success", "data": {"initial": {"total": 5}, "final": {}}}),
        (indmoney_parse, {"status": "success", "data": {}}),
        (parse_margin_response, {"leverage": "1"}),
        (parse_basket_margin_response, {"leverage": "1"}),
    ],
)
def test_a_broker_answer_without_the_total_gives_no_zero(parse, answer):
    result = parse(answer)

    assert result["status"] == "error" or result["data"]["total_margin_required"] is None


def test_indmoney_one_leg_unpriced_is_an_error_not_the_other_legs_sum(monkeypatch):
    legs = [{"securityID": "1"}, {"securityID": "2"}]
    answers = iter([{"status": "success", "data": {"total_margin": 90000}}, {"status": "error", "message": "Invalid token"}])
    monkeypatch.setattr(indmoney_api, "transform_margin_positions", lambda positions: legs)
    monkeypatch.setattr(indmoney_api, "get_httpx_client", lambda: None)
    monkeypatch.setattr(indmoney_api, "rate_limited_request", lambda *a, **k: SimpleNamespace(json=lambda: next(answers), text=""))

    response, body = indmoney_api.calculate_margin_api([LEG, LEG], "t")

    assert response.status_code != 200
    assert body["status"] == "error"
