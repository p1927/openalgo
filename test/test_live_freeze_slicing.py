"""A live order above the freeze quantity is sliced only when it is proven to reduce."""

from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  (services and restx_api import each other: this side first)
import services.basket_order_service as basket
import services.place_order_service as place
import services.reduce_only_service as reduce_only
import utils.freeze_slices as slices


class Broker:
    def __init__(self):
        self.sent = []

    def place_order_api(self, order, auth):
        self.sent.append(int(order["quantity"]))
        return SimpleNamespace(status=200), {"status": "success"}, f"id{len(self.sent)}"


def _order(action="SELL", quantity=4000, pricetype="MARKET"):
    return {
        "apikey": "k", "strategy": "s", "symbol": "NIFTYX", "exchange": "NFO", "product": "MIS",
        "action": action, "quantity": str(quantity), "pricetype": pricetype,
    }


@pytest.fixture
def held(monkeypatch):
    """4000 long, freeze 1800, lot 75."""
    reduce_only.reset_recent()
    book = {"quantity": 4000, "orders": []}
    monkeypatch.setattr(slices, "get_freeze_qty_for_option", lambda s, e: 1800)
    monkeypatch.setattr(slices, "_lot_size", lambda s, e: 75)
    monkeypatch.setattr(reduce_only, "get_analyze_mode", lambda: False)
    monkeypatch.setattr("database.auth_db.get_username_by_apikey", lambda key: "u")
    monkeypatch.setattr(reduce_only, "_orders", lambda *a: book["orders"])
    monkeypatch.setattr(
        reduce_only, "_positions",
        lambda *a: [{"symbol": "NIFTYX", "exchange": "NFO", "product": "MIS",
                     "quantity": book["quantity"]}],
    )
    yield book
    reduce_only.reset_recent()


def _send(order, broker):
    return reduce_only.send_freeze_safe(broker, order, "auth", "zerodha", "k")


@pytest.mark.parametrize("pricetype", ["MARKET", "SL-M", "LIMIT"])
def test_a_reducing_order_is_sliced_in_whole_lots(held, pricetype):
    broker = Broker()

    _, response, orderid = _send(_order(pricetype=pricetype), broker)

    assert broker.sent == [1800, 1800, 400] and orderid == "id1"
    assert response["orderids"] == ["id1", "id2", "id3"]


@pytest.mark.parametrize("order", [_order(action="BUY"), _order(quantity=4075)])
def test_an_order_not_proven_reducing_goes_as_it_came(held, order):
    broker = Broker()

    _send(order, broker)

    assert broker.sent == [int(order["quantity"])]


def test_the_same_exit_sent_again_is_not_sliced(held):
    broker = Broker()
    _send(_order(), broker)

    _send(_order(), broker)  # the book still shows 4000: the first one counts as in flight

    assert broker.sent == [1800, 1800, 400, 4000]


def test_place_order_and_basket_use_the_one_live_send(held, monkeypatch):
    for module in (place, basket):
        monkeypatch.setattr(module, "get_analyze_mode", lambda: False)
    broker = Broker()
    monkeypatch.setattr(place, "import_broker_module", lambda name: broker)
    monkeypatch.setattr(place.bus, "publish", lambda event: None)

    ok, response, _ = place.place_order_with_auth(_order(), "auth", "zerodha", _order())

    assert ok and broker.sent == [1800, 1800, 400] and len(response["orderids"]) == 3


def test_a_basket_inside_a_reduce_only_send_slices_and_counts_each_slice(held, monkeypatch):
    """The approved-queued and stop-loss path: the lock is already held, the legs run in a pool."""
    monkeypatch.setattr(basket, "get_analyze_mode", lambda: False)
    monkeypatch.setattr(basket.bus, "publish", lambda event: None)
    broker = Broker()
    monkeypatch.setattr(basket, "import_broker_module", lambda name: broker)
    data = {"apikey": "k", "strategy": "s", "orders": [_order()]}

    refused, result = reduce_only.send_reduce_only(
        data["orders"], "u", "k", "auth", "zerodha",
        lambda analyze: basket.process_basket_order_with_auth(data, "auth", "zerodha", data),
    )

    assert refused is None and broker.sent == [1800, 1800, 400]
    assert result[1]["results"][0]["orderids"] == ["id1", "id2", "id3"]
    assert [(s.quantity, s.orderid) for s in reduce_only._recent] == [
        (1800, "id1"), (1800, "id2"), (400, "id3"),
    ]
