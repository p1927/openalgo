"""An approval goes where the order was queued for: a Sandbox order never turns into a Live one (and
the reverse), and a reduce-only send is not made, or sliced, on anything it did not prove."""

from types import SimpleNamespace

import pytest
from test_pending_order_execution_service import _configure_execution

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.order_router_service as router
import services.pending_order_execution_service as execution
import services.place_order_service as place
import services.reduce_only_service as reduce_only
import utils.freeze_slices as slices

ORDER = {"strategy": "s", "symbol": "NIFTYX", "exchange": "NFO", "action": "BUY", "quantity": "75",
         "product": "MIS", "pricetype": "MARKET"}


@pytest.mark.parametrize("mode", [True, False])
def test_queueing_records_the_mode_the_order_was_meant_for(monkeypatch, mode):
    stored = []
    monkeypatch.setattr(router, "verify_api_key", lambda key: "u")
    monkeypatch.setattr(router, "create_pending_order", lambda u, t, data: stored.append(data) or 7)
    monkeypatch.setattr(router, "get_analyze_mode", lambda: mode, raising=False)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a, **k: None)
    monkeypatch.setattr(router, "_ping_approval", lambda *a: None)

    router.queue_order("k", {**ORDER, "apikey": "k"}, "placeorder")

    assert stored[0]["queued_analyze"] is mode


def test_an_unreadable_mode_at_queueing_is_recorded_as_unknown(monkeypatch):
    stored = []
    monkeypatch.setattr(router, "verify_api_key", lambda key: "u")
    monkeypatch.setattr(router, "create_pending_order", lambda u, t, data: stored.append(data) or 7)
    monkeypatch.setattr(router, "get_analyze_mode", lambda: 1 / 0)
    monkeypatch.setattr(router, "emit_from_any_thread", lambda *a, **k: None)
    monkeypatch.setattr(router, "_ping_approval", lambda *a: None)

    ok, _, _ = router.queue_order("k", dict(ORDER), "placeorder")

    assert ok and stored[0]["queued_analyze"] == "unknown"


@pytest.mark.parametrize("queued,now", [(True, False), (False, True), ("unknown", False), ("unknown", True)])
def test_an_order_queued_in_the_other_mode_is_not_sent(monkeypatch, queued, now):
    updates = _configure_execution(monkeypatch, "placeorder", {**ORDER, "queued_analyze": queued}, "zerodha")
    monkeypatch.setattr(execution, "get_analyze_mode", lambda: now, raising=False)
    monkeypatch.setattr(place, "place_order", lambda **k: pytest.fail("sent in the other mode"))

    ok, response, status = execution.execute_approved_order(42)

    assert not ok and status == 409 and "not sent" in response["message"]
    assert updates == [(42, None, "blocked")]


@pytest.mark.parametrize("queued", [True, False])
def test_an_order_queued_in_the_same_mode_is_sent_and_paper_stays_locked(monkeypatch, queued):
    _configure_execution(monkeypatch, "placeorder", {**ORDER, "queued_analyze": queued}, "zerodha")
    monkeypatch.setattr(execution, "get_analyze_mode", lambda: queued, raising=False)
    sent = []
    monkeypatch.setattr(
        place, "place_order",
        lambda **k: sent.append(k["order_data"]) or (True, {"status": "success"}, 200),
    )

    ok, _, _ = execution.execute_approved_order(42)

    assert ok and sent == [{**ORDER, **({"require_analyze": True} if queued else {})}]


class Broker:
    def __init__(self):
        self.sent = []

    def place_order_api(self, order, auth):
        self.sent.append(int(order["quantity"]))
        return SimpleNamespace(status=200), {"status": "success"}, f"id{len(self.sent)}"


@pytest.fixture
def held(monkeypatch):
    """4000 long, freeze 1800, lot 25."""
    reduce_only.reset_recent()
    monkeypatch.setattr(slices, "get_freeze_qty_for_option", lambda s, e: 1800)
    monkeypatch.setattr(slices, "_lot_size", lambda s, e: 25)
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: [])
    monkeypatch.setattr(
        reduce_only, "_positions",
        lambda *a: [{"symbol": "NIFTYX", "exchange": "NFO", "product": "MIS", "quantity": 4000}],
    )
    monkeypatch.setattr(reduce_only, "leftover_stops", lambda *a, **k: "")
    yield
    reduce_only.reset_recent()


def _exit(quantity):
    return {**ORDER, "apikey": "k", "action": "SELL", "quantity": str(quantity)}


def test_only_the_proven_quantity_is_sliced(held):
    """A roll's unflagged leg on the same symbol and side was never measured: it goes as it came."""
    broker = Broker()

    def send(paper_only):
        for quantity in (2000, 5000):
            reduce_only.send_freeze_safe(broker, _exit(quantity), "auth", "zerodha", "k")
        return True, {"status": "success", "results": []}, 200

    refused, _ = reduce_only.send_reduce_only([_exit(2000)], "u", "k", "auth", "zerodha", send)

    assert refused is None and broker.sent == [1800, 200, 5000]


def test_a_mode_switch_during_the_check_sends_nothing(held, monkeypatch):
    """A live stop-loss measured against the live book must not land in the sandbox as a success."""
    modes = iter([False, True])
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: next(modes))

    refused, result = reduce_only.send_reduce_only(
        [_exit(75)], "u", "k", "auth", "zerodha", lambda paper_only: pytest.fail("sent")
    )

    assert result is None and "mode changed" in refused
