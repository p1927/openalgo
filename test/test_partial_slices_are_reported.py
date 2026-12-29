"""Fork (Trade D676): a freeze-sliced exit that is only partly sent is never reported as refused, or
as nothing placed."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.basket_order_service as basket
import services.pending_order_execution_service as execution
import services.place_order_service as place
import services.split_order_service as split
import utils.freeze_slices as slices
from utils.httpx_client import UNANSWERED_ORDER_MESSAGE

ORDER = {"apikey": "k", "strategy": "s", "symbol": "NIFTYX", "exchange": "NFO", "action": "SELL",
         "quantity": "2000", "product": "NRML", "pricetype": "MARKET"}


def _place_with(second):
    """A broker that takes the first slice and answers ``second`` to the next."""
    sent = []

    def place_(data, auth):
        sent.append(data["quantity"])
        if len(sent) == 1:
            return SimpleNamespace(status=200), {"status": "success"}, "o1"
        return second

    return place_


@pytest.mark.parametrize("status,said", [
    (400, "was refused"), (500, "may have been placed"), (408, "may have been placed"),
    (None, "may have been placed"),
])
def test_only_a_refusal_is_called_one(status, said):
    second = (SimpleNamespace(status=status), {"status": "error", "message": "no margin"}, None)

    _, response, _ = slices.send_exit_slices(_place_with(second), ORDER, "auth", [1800, 200])

    assert said in response["message"] and response["closed_quantity"] == 1800


PARTLY = (
    SimpleNamespace(status=502),
    {"status": "error", "message": "Exit only partly sent: orders for 1800 of 2000 were accepted (o1).",
     "closed_quantity": 1800, "orderids": ["o1"]},
    None,
)


@pytest.mark.parametrize("module,call", [
    (basket, lambda: basket.place_single_order(dict(ORDER), None, "auth", 1, 0, "zerodha")),
    (split, lambda: split.place_single_order(dict(ORDER), None, "auth", 1, 1, "zerodha")),
])
def test_a_partly_sent_leg_is_not_a_refusal(monkeypatch, module, call):
    monkeypatch.setattr(module, "send_freeze_safe", lambda *a: PARTLY)

    row = call()

    assert row["outcome_unknown"] is True and "1800 of 2000" in row["message"]


@pytest.mark.parametrize("module", [place, basket, split])
def test_a_lost_reply_keeps_what_went(monkeypatch, module):
    import contextlib

    monkeypatch.setattr(module, "watch_for_unanswered_writes", lambda: contextlib.nullcontext(["x"]))
    monkeypatch.setattr(module, "send_freeze_safe", lambda *a: PARTLY)
    if module is place:
        monkeypatch.setattr(place, "get_analyze_mode", lambda: False)
        monkeypatch.setattr(place, "import_broker_module", lambda b: object())
        monkeypatch.setattr(place.bus, "publish", lambda event: None)
        _, row, _ = place.place_order_with_auth(dict(ORDER), "auth", "zerodha", dict(ORDER))
    elif module is basket:
        row = basket.place_single_order(dict(ORDER), None, "auth", 1, 0, "zerodha")
    else:
        row = split.place_single_order(dict(ORDER), None, "auth", 1, 1, "zerodha")

    assert "1800 of 2000" in row["message"] and UNANSWERED_ORDER_MESSAGE in row["message"]
