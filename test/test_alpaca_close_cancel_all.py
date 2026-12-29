"""Alpaca "close all" / "cancel all": never a success the broker did not confirm, never the empty sandbox."""

from unittest.mock import patch

import pytest

from broker.alpaca.api import order_api
from database import settings_db
from services import cancel_all_order_service, close_position_service


@pytest.fixture(autouse=True)
def _settings_db():
    settings_db.init_db()


def _alpaca(answer):
    return patch.object(order_api, "alpaca_request", return_value=answer)


@pytest.mark.parametrize(
    "answer, status, message",
    [
        ((207, [{"symbol": "AAPL", "status": 200}]), 200, "All Open Positions Squared Off"),
        ((200, []), 200, "No Open Positions Found"),
        ((207, [{"symbol": "AAPL", "status": 200}, {"symbol": "TSLA", "status": 403}]), 502, "TSLA"),
        ((599, {"message": "timeout"}), 502, "timeout"),
    ],
)
def test_close_all(answer, status, message):
    with _alpaca(answer):
        body, code = order_api.close_all_positions("k", "k")
    assert code == status
    assert message in body["message"]


def test_cancel_all_reports_each_order_and_raises_when_unsent():
    with _alpaca((207, [{"id": "a", "status": 200}, {"id": "b", "status": 500}])):
        assert order_api.cancel_all_orders_api({}, "k") == (["a"], ["b"])
    with _alpaca((599, {"message": "down"})), pytest.raises(RuntimeError):
        order_api.cancel_all_orders_api({}, "k")


@pytest.mark.parametrize(
    "service, call",
    [
        (close_position_service, "close_position_with_auth"),
        (cancel_all_order_service, "cancel_all_orders_with_auth"),
    ],
)
def test_analyze_mode_reaches_alpaca_paper_not_the_sandbox(service, call):
    with patch.object(service, "get_analyze_mode", return_value=True), patch.object(service.bus, "publish"):
        with _alpaca((207, [])) as sent:
            ok, _, code = getattr(service, call)({"require_analyze": True}, "k", "alpaca", {})
    assert (ok, code) == (True, 200)
    # A close also reads the order book afterwards, so the DELETE is not the last call.
    assert "DELETE" in [c.args[0] for c in sent.call_args_list]
