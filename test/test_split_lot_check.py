"""A split order with a child that is not a multiple of the lot sends nothing."""

from types import SimpleNamespace

import pytest

from services import split_order_service
from utils import symbol_utils


@pytest.fixture
def lot_65(monkeypatch):
    monkeypatch.setattr(symbol_utils, "get_symbol_info", lambda s, e: SimpleNamespace(lotsize=65))


@pytest.mark.parametrize(
    "total,size,refused",
    [(130, 65, False), (65, 100, False), (195, 130, False), (100, 65, True), (130, 100, True)],
)
def test_every_child_must_be_a_lot_multiple(lot_65, total, size, refused):
    assert bool(symbol_utils.split_lot_refusal("NIFTY31DEC3024000CE", "NFO", total, size)) is refused


def test_a_share_has_no_lot(lot_65):
    assert symbol_utils.split_lot_refusal("INFY", "NSE", 7, 3) == ""


@pytest.mark.parametrize("analyze", [False, True])
def test_a_refused_split_places_no_child(lot_65, monkeypatch, analyze):
    monkeypatch.setattr(split_order_service, "get_analyze_mode", lambda: analyze)
    monkeypatch.setattr(split_order_service, "import_broker_module", lambda b: pytest.fail("sent"))
    monkeypatch.setattr(split_order_service, "has_own_paper_venue", lambda b: pytest.fail("sent"))
    monkeypatch.setattr(split_order_service.bus, "publish", lambda event: None)
    data = {"symbol": "NIFTY31DEC3024000CE", "exchange": "NFO", "quantity": 130, "splitsize": 100}

    ok, response, status = split_order_service.split_order_with_auth(data, "token", "zerodha", dict(data))

    assert (ok, status) == (False, 400)
    assert "lot size 65" in response["message"]
