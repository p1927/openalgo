"""A push that states no filled quantity must never read, or be relayed, as 0.

Trade backlog 2026-12-30-order-update-adapters-send-zero-for-unstated-fill. Each
broker's normalizer is fed a cancel that carries no fill figure, and again with
an explicit 0, and the result is followed into the event and out to clients.
"""

import atexit
import importlib
import json
import logging
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DB = Path(__file__).resolve().parents[1] / "tmp" / "test_order_update_unstated_fill.db"
TEST_DB.parent.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("DATABASE_URL", f"sqlite:///{TEST_DB.as_posix()}")
os.environ.setdefault("API_KEY_PEPPER", "a" * 64)
atexit.register(lambda: TEST_DB.unlink(missing_ok=True))

import websocket_proxy  # noqa: E402, F401  (must load before broker streaming modules)
from events import OrderUpdateEvent  # noqa: E402


def _adapter(broker, cls_name):
    module = importlib.import_module(f"broker.{broker}.streaming.{broker}_order_adapter")
    adapter = object.__new__(getattr(module, cls_name))
    adapter.logger = logging.getLogger("unstated-fill")
    adapter.user_id = "u1"
    return adapter


def _function(broker, name):
    return getattr(
        importlib.import_module(f"broker.{broker}.streaming.{broker}_order_adapter"), name
    )


def _json(broker, cls_name, message):
    return lambda fill: _adapter(broker, cls_name).normalize(json.dumps(message(fill)))


def _noren(broker, cls_name):
    return _json(
        broker,
        cls_name,
        lambda fill: {
            "t": "om",
            "norenordno": "1",
            "status": "CANCELED",
            "reporttype": "Canceled",
            "qty": "10",
            **({} if fill is None else {"fillshares": fill}),
        },
    )


def _plain(broker, cls_name, base, key):
    return _json(broker, cls_name, lambda fill: {**base, **({} if fill is None else {key: fill})})


def _postback(name, base, key):
    def run(fill):
        from blueprints import postback

        return getattr(postback, name)({**base, **({} if fill is None else {key: fill})})

    return run


def _protobuf_nubra(fill):
    # Field 14 of the intent response is the filled quantity.
    from google.protobuf.any_pb2 import Any as ProtoAny

    def varint(number, value):
        out = bytearray([number << 3])
        while True:
            out.append(value & 0x7F | (0x80 if value > 0x7F else 0))
            value >>= 7
            if not value:
                return bytes(out)

    response = varint(1, 7) + varint(2, 5) + varint(13, 10)
    if fill is not None:
        response += varint(14, int(fill))
    update = bytes([0x0A, len(response)]) + response
    inner = ProtoAny(type_url="x/NubraToClientIntentUpdate", value=update)
    outer = ProtoAny(type_url="x/Any", value=inner.SerializeToString())
    return _adapter("nubra", "NubraOrderUpdateAdapter").normalize(outer.SerializeToString())


def _groww(fill):
    push = {"growwOrderId": "1", "orderStatus": "CANCELLED", "qty": 10}
    if fill is not None:
        push["filledQty"] = int(fill)
    return _adapter("groww", "GrowwOrderUpdateAdapter")._fields_from(push, None)


def _sahi(fill):
    row = {"order_id": "1", "status": "CANCELLED", "qty": 10}
    if fill is not None:
        row["filled_qty"] = int(fill)
    return _function("sahi", "normalize_order")(row)


def _flattrade(fill):
    frame = {"t": "om", "norenordno": "1", "status": "CANCELED", "qty": "10"}
    if fill is not None:
        frame["fillshares"] = fill
    return _function("flattrade", "normalize_order_frame")(frame)


def _nuvama(fill):
    data = {"pTyp": "ORDER_UPDATE", "oID": "1", "sts": "cancelled", "tQty": "10"}
    if fill is not None:
        data["fQty"] = fill
    return _function("nuvama", "normalize_order_update")(data)


def _iifl(fill):
    data = {"brokerOrderId": "1", "orderStatus": "CANCELLED", "quantity": "10"}
    if fill is not None:
        data["filledQuantity"] = fill
    adapter = object.__new__(_function("iiflcapital", "IiflCapitalOrderUpdateAdapter"))
    return adapter._normalize_order(data)


def _tradejini(fill):
    event = {"evntType": "orders", "orderId": "1", "status": "cancelled", "qty": 10}
    if fill is not None:
        event["fillQty"] = fill
    return _adapter("tradejini", "TradejiniOrderUpdateAdapter").normalize_event(event)


def _pocketful(fill):
    record = {"oms_order_id": "1", "order_status": "CANCELLED", "quantity": 10}
    if fill is not None:
        record["filled_quantity"] = fill
    return _adapter("pocketful", "PocketfulOrderUpdateAdapter").normalize(record)


def _rmoney(fill):
    order = {"AppOrderID": 1, "OrderStatus": "Cancelled", "OrderQuantity": 10}
    if fill is not None:
        order["CumulativeQuantity"] = fill
    return _adapter("rmoney", "RmoneyOrderUpdateAdapter")._order_fields(order)


def _zerodha(fill):
    data = {"order_id": "1", "status": "CANCELLED", "quantity": 10}
    if fill is not None:
        data["filled_quantity"] = fill
    return _adapter("zerodha", "ZerodhaOrderUpdateAdapter").normalize(
        json.dumps({"type": "order", "data": data})
    )


CASES = {
    "aliceblue": _noren("aliceblue", "AliceBlueOrderUpdateAdapter"),
    "definedge": _noren("definedge", "DefinedgeOrderUpdateAdapter"),
    "shoonya": _noren("shoonya", "ShoonyaOrderUpdateAdapter"),
    "tradesmart": _noren("tradesmart", "TradeSmartOrderUpdateAdapter"),
    "zebu": _noren("zebu", "ZebuOrderUpdateAdapter"),
    "flattrade": _flattrade,
    "angel": lambda fill: _adapter("angel", "AngelOrderUpdateAdapter").normalize(
        json.dumps(
            {
                "order-status": "AB02",
                "orderData": {
                    "orderid": "1",
                    "quantity": "10",
                    **({} if fill is None else {"filledshares": fill}),
                },
            }
        )
    ),
    "upstox": _plain(
        "upstox",
        "UpstoxOrderUpdateAdapter",
        {"order_id": "1", "status": "cancelled", "quantity": 10},
        "filled_quantity",
    ),
    "arrow": _plain(
        "arrow",
        "ArrowOrderUpdateAdapter",
        {"id": "1", "orderStatus": "CANCELLED", "quantity": "10"},
        "cumulativeFillQty",
    ),
    "motilal": _plain(
        "motilal",
        "MotilalOrderUpdateAdapter",
        {"uniqueorderid": "1", "orderstatus": "Cancel", "orderqty": 10},
        "qtytradedtoday",
    ),
    "fivepaisa": _plain(
        "fivepaisa",
        "FivepaisaOrderUpdateAdapter",
        {"ReqType": "C", "BrokerOrderID": 1, "Status": "Cancelled", "OrderQty": 10},
        "TotalTradedQty",
    ),
    "indmoney": _plain(
        "indmoney",
        "IndmoneyOrderUpdateAdapter",
        {"order_id": "1", "order_status": "C", "req_quantity": 10},
        "filled_quantity",
    ),
    "nubra": _protobuf_nubra,
    "groww": _groww,
    "sahi": _sahi,
    "nuvama": _nuvama,
    "iiflcapital": _iifl,
    "tradejini": _tradejini,
    "pocketful": _pocketful,
    "rmoney": _rmoney,
    "zerodha": _zerodha,
    "postback-zerodha": _postback(
        "_normalize_zerodha", {"order_id": "1", "status": "CANCELLED"}, "filled_quantity"
    ),
    "postback-dhan": _postback(
        "_normalize_dhan", {"orderId": "1", "orderStatus": "CANCELLED"}, "filled_qty"
    ),
    "postback-fyers": _postback("_normalize_fyers", {"id": "1", "status": 1}, "filledQty"),
    "postback-upstox": _postback(
        "_normalize_upstox", {"order_id": "1", "status": "cancelled"}, "filled_quantity"
    ),
    "postback-angel": _postback(
        "_normalize_angel", {"orderid": "1", "status": "cancelled"}, "filledshares"
    ),
    "postback-aliceblue": _postback(
        "_normalize_aliceblue", {"norenordno": "1", "status": "CANCELED"}, "fillshares"
    ),
}

# Brokers that nest the order one level down: the frame, where, and the fill's key.
_NESTED = {
    "kotak": (
        "KotakOrderUpdateAdapter",
        {"type": "order", "data": {"nOrdNo": "1", "ordSt": "cancelled", "qty": 10}},
        "data",
        "fldQty",
    ),
    "dhan": (
        "DhanOrderUpdateAdapter",
        {"Type": "order_alert", "Data": {"orderNo": "1", "status": "Cancelled", "quantity": 10}},
        "Data",
        "tradedQty",
    ),
    "fyers": (
        "FyersOrderUpdateAdapter",
        {"orders": {"id": "1", "org_ord_status": 1, "qty": 10}},
        "orders",
        "qty_filled",
    ),
}
BROKERS = sorted([*CASES, *_NESTED])


def _run(broker, fill):
    if broker in CASES:
        return CASES[broker](fill)
    cls, frame, part, key = _NESTED[broker]
    order = {**frame[part], **({} if fill is None else {key: fill})}
    return _adapter(broker, cls).normalize(json.dumps({**frame, part: order}))


@pytest.mark.parametrize("broker", BROKERS)
def test_no_fill_figure_is_not_relayed_as_zero(broker):
    fields = _run(broker, None)
    assert fields, "the sample frame was not recognised"
    event = OrderUpdateEvent(**fields)

    assert event.filled_unstated
    assert "filled_quantity" not in event.stated_fill()


@pytest.mark.parametrize("broker", BROKERS)
def test_a_stated_zero_stays_zero(broker):
    event = OrderUpdateEvent(**_run(broker, "0"))

    assert not event.filled_unstated
    assert event.stated_fill()["filled_quantity"] == 0


def test_an_iifl_trade_frame_without_a_quantity_completes_nothing():
    adapter = object.__new__(_function("iiflcapital", "IiflCapitalOrderUpdateAdapter"))

    assert adapter._normalize_trade({"brokerOrderId": "1", "tradedPrice": "10"}) is None


def test_an_unfilled_quantity_is_not_derived_from_an_unknown_fill():
    event = OrderUpdateEvent(**_run("upstox", None))

    assert "pending_quantity" not in event.stated_fill()


def _capture(monkeypatch, module, attribute):
    sent = []
    monkeypatch.setattr(module, attribute, lambda *args: sent.append(args[-1]))
    return sent


def test_clients_get_no_zero_over_either_socket(monkeypatch):
    from subscribers import socketio_subscriber, wsproxy_subscriber
    from websocket_proxy.connection_manager import SharedZmqPublisher

    class Publisher:
        connected = True

        def __init__(self):
            self.sent = []

        def publish(self, topic, payload):
            self.sent.append(payload)

    publisher = Publisher()
    monkeypatch.setattr(SharedZmqPublisher, "instance", classmethod(lambda cls: publisher))
    emitted = _capture(monkeypatch, socketio_subscriber.socketio, "emit")
    event = OrderUpdateEvent(
        orderid="1", order_status="cancelled", filled_quantity=None, request_data={"user_id": "u1"}
    )

    socketio_subscriber.on_order_update(event)
    wsproxy_subscriber.on_order_update(event)

    for payload in (emitted[0], publisher.sent[0]):
        assert "filled_quantity" not in payload


@pytest.mark.parametrize("status", ["partially filled", "partial"])
def test_the_strategy_book_books_nothing_for_an_unknown_part_fill(monkeypatch, status):
    from subscribers import strategy_book_subscriber

    booked = []
    monkeypatch.setattr(strategy_book_subscriber, "apply_fill", lambda **kw: booked.append(kw))
    for filled in (None, 0):
        strategy_book_subscriber.on_order_update(
            OrderUpdateEvent(orderid="1", order_status=status, quantity=10, filled_quantity=filled)
        )

    assert booked == []


def test_a_watch_on_a_cancel_does_not_say_nothing_filled():
    from services.agent import order_watches, routine_calls

    event = OrderUpdateEvent(
        orderid="1", order_status="cancelled", quantity=10, filled_quantity=None, action="BUY"
    )

    assert order_watches.state_of_update(event).filled is None
    assert "filled" not in routine_calls._order(event).details
    assert order_watches.state_of_order({"order_status": "cancelled"}).filled is None
    assert (
        order_watches.state_of_order(
            {"order_status": "cancelled", "quantity": 10, "filled_quantity": 4}
        ).filled
        == 4
    )


def test_the_polled_book_publishes_unknown_as_unknown(monkeypatch):
    from websocket_proxy import order_adapter

    published = _capture(monkeypatch, order_adapter.bus, "publish")
    order_adapter.PollingOrderUpdateAdapter("groww", "u1")._publish_order(
        {"orderid": "1", "order_status": "cancelled", "quantity": 10}
    )

    assert published[0].filled_unstated
    assert "pending_quantity" not in published[0].stated_fill()
