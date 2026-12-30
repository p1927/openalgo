"""Fork (Trade): a condition node takes no branch on a value it could not read.

A missing price, fund figure or position quantity read as 0 made "price below",
"not_exists" or a zero minimum true, and the order behind the branch was sent.
"""

import pytest

from services import flow_executor_service as fes
from services.flow_openalgo_client import FlowOpenAlgoClient


class _Client(FlowOpenAlgoClient):
    def __init__(self, quote=None, funds=None, positions=None):
        self.quote, self.funds_data, self.positions = quote, funds, positions

    def get_quotes(self, symbol, exchange):
        return {"status": "success", "data": self.quote}

    def funds(self):
        return {"status": "success", "data": self.funds_data}

    def positionbook(self):
        return {"status": "success", "data": self.positions}


def _executor(**reads):
    return fes.NodeExecutor(_Client(**reads), fes.WorkflowContext(), [])


def _refused(result):
    assert result["status"] == "error", result
    assert not result.get("condition"), result


UNREAD_QUOTES = [None, {}, {"ltp": None}, {"ltp": 0}, {"ltp": "nan"}, {"ltp": "-"}]


@pytest.mark.parametrize("quote", UNREAD_QUOTES)
def test_price_condition_without_a_price(quote):
    node = {"symbol": "SBIN", "operator": "<", "value": 500}
    _refused(_executor(quote=quote).execute_price_condition(node))


@pytest.mark.parametrize("quote", UNREAD_QUOTES)
def test_price_alert_without_a_price(quote):
    node = {"symbol": "SBIN", "condition": "less_than", "price": 500}
    _refused(_executor(quote=quote).execute_price_alert(node))


def test_change_percent_needs_both_prices():
    node = {"symbol": "SBIN", "field": "change_percent", "operator": "<", "value": 1}
    _refused(_executor(quote={"ltp": 100}).execute_price_condition(node))


@pytest.mark.parametrize(
    "node",
    [
        {"symbol": "SBIN", "condition": "greater_than"},
        {"symbol": "SBIN", "condition": "greater_than", "price": "{{missing}}"},
        {"symbol": "SBIN", "condition": "outside_channel", "priceUpper": "{{missing}}"},
    ],
)
def test_price_alert_without_a_level(node):
    _refused(_executor(quote={"ltp": 100}).execute_price_alert(node))


def test_price_condition_without_a_level():
    node = {"symbol": "SBIN", "operator": ">"}
    _refused(_executor(quote={"ltp": 100}).execute_price_condition(node))


@pytest.mark.parametrize("funds", [None, {}, {"availablecash": None}, {"availablecash": "nan"}])
def test_fund_check_without_the_figure(funds):
    _refused(_executor(funds=funds).execute_fund_check({"minAvailable": 0}))


def test_fund_check_with_an_unresolved_minimum():
    executor = _executor(funds={"availablecash": "100.00"})
    _refused(executor.execute_fund_check({"minAvailable": "{{missing}}"}))


@pytest.mark.parametrize(
    "positions",
    [None, {}, [{"symbol": "SBIN", "exchange": "NSE", "product": "MIS"}]]
    + [[{"symbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": ""}]],
)
def test_position_check_without_a_quantity(positions):
    node = {"symbol": "SBIN", "condition": "not_exists"}
    _refused(_executor(positions=positions).execute_position_check(node))


def test_position_check_without_pnl_or_threshold():
    row = {"symbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": 5}
    _refused(
        _executor(positions=[row]).execute_position_check(
            {"symbol": "SBIN", "condition": "pnl_below", "threshold": 100}
        )
    )
    _refused(
        _executor(positions=[row]).execute_position_check(
            {"symbol": "SBIN", "condition": "quantity_above", "threshold": "{{missing}}"}
        )
    )


def test_read_values_still_answer():
    row = {"symbol": "SBIN", "exchange": "NSE", "product": "MIS", "quantity": "5", "pnl": 0}
    executor = _executor(quote={"ltp": "100"}, funds={"availablecash": "0.00"}, positions=[row])
    assert executor.execute_price_condition({"symbol": "SBIN", "operator": "<", "value": 500})[
        "condition"
    ]
    assert executor.execute_price_alert({"symbol": "SBIN", "condition": "less_than", "price": 500})[
        "condition"
    ]
    assert executor.execute_fund_check({"minAvailable": 0})["condition"]
    assert executor.execute_position_check({"symbol": "SBIN"})["condition"]
    assert executor.execute_position_check({"symbol": "TCS", "condition": "not_exists"})[
        "condition"
    ]


@pytest.mark.parametrize("quote", UNREAD_QUOTES)
def test_subscribe_ltp_stores_no_unread_price(quote, monkeypatch):
    executor = _executor(quote=quote)
    monkeypatch.setattr(executor, "_get_websocket_data", lambda *a, **k: None)
    result = executor.execute_subscribe_ltp({"symbol": "SBIN"})
    assert result["status"] == "error"
    assert executor.context.get_variable("ltp") is None
