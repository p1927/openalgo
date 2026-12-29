"""A caller cannot use the square-off's own strategy name, which the square-off sweep leaves resting (Trade)."""

import pytest

from services import sandbox_service as svc


@pytest.mark.parametrize("call", ["place", "gtt"])
def test_auto_square_off_name_is_refused(monkeypatch, call):
    monkeypatch.setattr(svc, "get_user_id_from_apikey", lambda key: "u1")
    order = {"symbol": "SBIN", "exchange": "NSE", "quantity": 1, "strategy": "AUTO_SQUARE_OFF"}
    if call == "place":
        ok, body, status = svc.sandbox_place_order(order, "k", order)
    else:
        ok, body, status = svc.sandbox_place_gtt_order(order, "k")
    assert (ok, status) == (False, 400)
    assert "reserved" in body["message"]
