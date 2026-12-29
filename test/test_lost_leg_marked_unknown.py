"""A leg whose broker reply was lost, or a success with no order id, may be live: split and
multi-leg option rows must say ``outcome_unknown``, as basket rows do."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (import order: the services cycle through restx_api)
from services import options_multiorder_service as multi
from services import place_options_order_service as single
from services import split_order_service as split

LEG = {"symbol": "X", "exchange": "NFO", "action": "BUY", "quantity": 75, "offset": None}


def _service_row(module, monkeypatch, reply):
    monkeypatch.setattr(module, "place_order", lambda **_kw: reply)
    name = "place_single_split_order_for_leg" if module is multi else "place_single_split_order"
    return getattr(module, name)(LEG, "key", 1, 1)


@pytest.mark.parametrize("module", [multi, single])
@pytest.mark.parametrize(
    "reply,unknown",
    [
        ((False, {"message": "lost"}, 500), True),
        ((True, {"orderid": None}, 200), True),
        ((False, {"message": "no funds"}, 400), False),
        ((True, {"orderid": "1"}, 200), False),
    ],
)
def test_split_slice_of_an_option_order(module, reply, unknown, monkeypatch):
    assert _service_row(module, monkeypatch, reply).get("outcome_unknown", False) is unknown


@pytest.mark.parametrize("status,orderid,unknown", [(500, None, True), (200, None, True), (400, None, False), (200, "1", False)])
def test_split_order_slice(status, orderid, unknown):
    broker = SimpleNamespace(place_order_api=lambda *_a: (SimpleNamespace(status=status), {}, orderid))
    row = split.place_single_order(LEG, broker, "token", 1, 1)
    assert row.get("outcome_unknown", False) is unknown


@pytest.mark.parametrize("splitsize", [0, 75])
def test_multiorder_leg_with_a_lost_reply(splitsize, monkeypatch):
    monkeypatch.setattr(multi, "place_order", lambda **_kw: (False, {"message": "lost"}, 500))
    monkeypatch.setattr(multi, "get_analyze_mode", lambda: False)
    leg = {**LEG, "splitsize": splitsize}
    row = multi.resolve_and_place_leg(leg, {"strategy": "s"}, "key", 0, 1)
    assert row["status"] == "error" and row["outcome_unknown"] is True
