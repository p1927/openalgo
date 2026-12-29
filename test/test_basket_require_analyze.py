"""A basket confirmed as paper is never sent live, even if the mode flipped after the caller checked."""

from unittest.mock import patch

from restx_api.schemas import BasketOrderSchema
from services import basket_order_service as svc

LEG = {"symbol": "NIFTY", "exchange": "NFO", "action": "BUY", "quantity": 75}


def test_require_analyze_refuses_the_live_pipe():
    body = BasketOrderSchema().load(
        {"apikey": "k", "strategy": "s", "orders": [LEG], "require_analyze": True}
    )
    with (
        patch.object(svc, "get_analyze_mode", return_value=False),
        patch.object(svc, "import_broker_module") as broker,
    ):
        ok, response, status = svc.process_basket_order_with_auth(body, "token", "zerodha", body)
    assert (ok, status) == (False, 409), response
    broker.assert_not_called()
