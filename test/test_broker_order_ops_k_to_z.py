"""Cancel, modify, cancel all and the books never read a failure as success, brokers k to z. Fakes only."""

import importlib
import json
from types import SimpleNamespace

import pytest

import restx_api  # noqa: F401  # isort: skip

REFUSAL = {"stat": "Not_Ok", "status": "error", "type": "error", "emsg": "Session expired",
           "message": "Session expired", "statusMessage": "Session expired",
           "description": "Session expired"}  # fmt: skip


def _api(broker):
    return importlib.import_module(f"broker.{broker}.api.order_api")


def _mapping(broker):
    return importlib.import_module(f"broker.{broker}.mapping.order_data")


def _http(monkeypatch, m, body, status=200):
    """Every request the plugin makes is answered with ``body``."""
    response = SimpleNamespace(
        status_code=status, text=json.dumps(body), json=lambda: body,
        raise_for_status=lambda: None, is_success=status < 300,
    )  # fmt: skip
    answer = lambda *a, **k: response  # noqa: E731
    client = SimpleNamespace(post=answer, put=answer, delete=answer, get=answer, request=answer)
    for name, fake in {
        "get_httpx_client": lambda: client,
        "post": answer,
        "resolve_uid": lambda auth: "U1",
        "get_token": lambda s, e: "999",
        "get_br_symbol": lambda s, e: s,
        "transform_modify_order_data": lambda *a, **k: {},
    }.items():
        if hasattr(m, name):
            monkeypatch.setattr(m, name, fake)
    monkeypatch.setenv("BROKER_API_KEY", "U1:::K")


AUTH = "t:::s:::https://fake.invalid:::a"
ORDER = {"orderid": "1", "symbol": "SBIN", "exchange": "NSE", "quantity": "1"}


@pytest.mark.parametrize("op", ["cancel", "modify"])
@pytest.mark.parametrize(
    "broker", ["kotak", "motilal", "rmoney", "samco", "shoonya", "tradesmart", "wisdom", "zebu", "zerodha"]
)
def test_a_refusal_sent_with_http_200_is_not_done(monkeypatch, broker, op):
    m = _api(broker)
    _http(monkeypatch, m, REFUSAL)
    if broker == "motilal" and op == "modify":
        monkeypatch.setattr(m, "_fetch_order_details", lambda o, a: ({"x": 1}, None))
        monkeypatch.setattr(m, "_resolve_lotsize", lambda s, e: (1, None))
    if broker == "zerodha" and op == "modify":
        monkeypatch.setattr(m, "transform_modify_order_data", lambda d: dict.fromkeys(
            ["order_type", "quantity", "price", "disclosed_quantity", "validity"], "1"))  # fmt: skip
    if op == "cancel":
        response, status = m.cancel_order("1", AUTH)
    else:
        response, status = m.modify_order(dict(ORDER), AUTH)
    assert status != 200 and response["status"] == "error"


@pytest.mark.parametrize("broker", ["rmoney", "wisdom"])
def test_an_xts_success_is_done(monkeypatch, broker):
    m = _api(broker)
    _http(monkeypatch, m, {"type": "success", "result": {"AppOrderID": 77}})
    assert m.cancel_order("77", AUTH)[1] == 200
    response, status = m.modify_order(dict(ORDER, orderid="77"), AUTH)
    assert (status, response["orderid"]) == (200, 77)


def _noren(*statuses):
    return [{"norenordno": str(i), "status": s} for i, s in enumerate(statuses)]


def _xts(*statuses):
    return {"type": "success", "result": [{"AppOrderID": str(i), "OrderStatus": s} for i, s in enumerate(statuses)]}


#: broker -> (book builder, working statuses, finished status)
WORKING = {
    "kotak": (lambda *s: {"stat": "Ok", "data": [{"nOrdNo": str(i), "ordSt": x} for i, x in enumerate(s)]},
              ["open", "trigger pending", "validation pending", "modify pending",
               "after market order req received"], "complete"),
    "motilal": (lambda *s: {"status": "SUCCESS", "data": [
        {"uniqueorderid": str(i), "orderstatus": x} for i, x in enumerate(s)]},
        ["Confirm", "Sent", "Partial", "Unknown"], "Traded"),
    "nubra": (lambda *s: {"orders": {
        bucket: [{"intentOrderId": i}] for i, bucket in enumerate(s)}}, ["open", "gtt"], "executed"),
    "nuvama": (lambda *s: {"data": {"ord": [{"ordID": str(i), "sts": x} for i, x in enumerate(s)]}},
               ["open", "trigger pending", "open pending"], "complete"),
    "rmoney": (_xts, ["New", "PartiallyFilled", "Replaced", "PendingNew", "Trigger Pending"], "Filled"),
    "wisdom": (_xts, ["New", "PartiallyFilled", "Replaced", "PendingNew", "Trigger Pending"], "Filled"),
    "sahi": (lambda *s: {"orders": [{"order_id": str(i), "status": x} for i, x in enumerate(s)]},
             ["Open", "OpenPartial", "AwaitingTrigger"], "Completed"),
    "samco": (lambda *s: {"status": "Success", "orderBookDetails": [
        {"orderNumber": str(i), "orderStatus": x} for i, x in enumerate(s)]},
        ["Open", "Pending", "Trigger Pending", "Ordered", "After Market Order Req Received"], "Executed"),
    "shoonya": (_noren, ["OPEN", "TRIGGER_PENDING", "PENDING"], "COMPLETE"),
    "tradesmart": (_noren, ["OPEN", "TRIGGER_PENDING", "PENDING"], "COMPLETE"),
    "zebu": (_noren, ["OPEN", "TRIGGER_PENDING", "PENDING"], "COMPLETE"),
    "upstox": (lambda *s: {"status": "success", "data": [
        {"order_id": str(i), "status": x} for i, x in enumerate(s)]},
        ["open", "trigger pending", "after market order req received", "modify pending"], "complete"),
    "zerodha": (lambda *s: {"status": "success", "data": [
        {"order_id": str(i), "status": x} for i, x in enumerate(s)]},
        ["OPEN", "TRIGGER PENDING", "AMO REQ RECEIVED", "OPEN PENDING", "MODIFY PENDING"], "COMPLETE"),
}  # fmt: skip


def _cancel_all(monkeypatch, module_sleep, broker, book):
    m = _api(broker)
    cancelled = []

    def cancel(orderid, auth, *a):
        cancelled.append(str(orderid))
        return {"status": "success"}, 200

    monkeypatch.setattr(m, "get_order_book", lambda auth: book)
    monkeypatch.setattr(m, "cancel_order", cancel)
    if hasattr(m, "_cancel_row"):
        monkeypatch.setattr(m, "_cancel_row", lambda o, a: cancelled.append(o["ordID"]) or SimpleNamespace(ok=True))
    if broker == "nubra":
        module_sleep(m, lambda s: None)
    return m.cancel_all_orders_api({}, AUTH), cancelled


@pytest.mark.parametrize("broker", sorted(WORKING))
def test_cancel_all_cancels_every_working_order(monkeypatch, module_sleep, broker):
    build, working, finished = WORKING[broker]
    (done, failed), cancelled = _cancel_all(monkeypatch, module_sleep, broker, build(*working, finished))
    assert cancelled == [str(i) for i in range(len(working))]
    assert len(done) == len(working) and not failed


@pytest.mark.parametrize("broker", sorted(set(WORKING) - {"nubra"}) + ["mstock"])
@pytest.mark.parametrize("book", [REFUSAL, {}], ids=["refused", "unreadable"])
def test_cancel_all_of_an_unread_book_is_not_success(monkeypatch, module_sleep, broker, book):
    if broker in ("nuvama", "sahi") and not book:
        pytest.skip("their get_order_book turns an unreadable reply into status error")
    if broker == "zerodha" and not book:
        pytest.skip("Kite's get_api_response raises on an unreadable reply")
    with pytest.raises(RuntimeError):
        _cancel_all(monkeypatch, module_sleep, broker, book)


@pytest.mark.parametrize(
    "broker,book",
    [
        ("kotak", {"stat": "Not_Ok", "emsg": "No Data"}),
        ("motilal", {"status": "ERROR", "message": "No data found"}),
        ("mstock", {"status": False, "message": "No data", "data": None}),
        ("samco", {"status": "Failure", "statusMessage": "No data found"}),
        ("shoonya", {"stat": "Not_Ok", "emsg": 'Error Occurred : 5 "no data"'}),
        ("zebu", {"stat": "Not_Ok", "emsg": 'Error Occurred : 5 "no data"'}),
        ("tradesmart", {"stat": "Not_Ok", "emsg": "no data"}),
        ("rmoney", {"type": "error", "description": "No data found"}),
        ("wisdom", {"type": "success", "result": []}),
    ],
)
def test_cancel_all_of_an_empty_book(monkeypatch, module_sleep, broker, book):
    assert _cancel_all(monkeypatch, module_sleep, broker, book)[0] == ([], [])


@pytest.mark.parametrize("fn", ["map_order_data", "map_trade_data"])
@pytest.mark.parametrize(
    "broker,response",
    [
        ("kotak", {"stat": "Not_Ok", "emsg": "Session expired"}),
        ("mstock", {}),
        ("mstock", {"status": False, "message": "Invalid token", "data": None}),
        ("nubra", {}),
        ("nubra", {"error": "Rate limit exceeded."}),
        ("rmoney", {"type": "error", "description": "Session expired"}),
        ("wisdom", {"type": "error", "description": "Session expired"}),
        ("samco", {}),
        ("samco", {"status": "Failure", "statusMessage": "Session expired"}),
        ("shoonya", {"stat": "Not_Ok", "emsg": "Session Expired"}),
        ("zebu", {"stat": "Not_Ok", "emsg": "Session Expired"}),
        ("tradesmart", {"stat": "Not_Ok", "emsg": "Session Expired"}),
    ],
)
def test_a_failed_read_is_not_an_empty_book(broker, response, fn):
    with pytest.raises(ValueError):
        getattr(_mapping(broker), fn)(response)


@pytest.mark.parametrize("fn", ["map_order_data", "map_trade_data"])
@pytest.mark.parametrize(
    "broker,response",
    [
        ("kotak", {"stat": "Not_Ok", "emsg": "No Data"}),
        ("mstock", {"status": True, "data": None}),
        ("nubra", {"orders": {}}),
        ("rmoney", {"type": "success", "result": []}),
        ("wisdom", {"type": "success", "result": []}),
        ("samco", {"status": "Failure", "statusMessage": "No data found"}),
        ("shoonya", {"stat": "Not_Ok", "emsg": "no data"}),
        ("zebu", {"stat": "Not_Ok", "emsg": "no data"}),
        ("tradesmart", {"stat": "Not_Ok", "emsg": "no data"}),
    ],
)
def test_an_empty_book_still_reads_as_empty(broker, response, fn):
    assert not getattr(_mapping(broker), fn)(response)


@pytest.mark.parametrize("read", ["get_order_book", "get_trade_book", "_get_all_open_orders"])
def test_deltaexchange_failed_read_is_not_empty(monkeypatch, read):
    m = _api("deltaexchange")
    monkeypatch.setattr(m, "get_api_response", lambda *a, **k: {"success": False, "error": "rate_limited"})
    if read == "_get_all_open_orders":
        with pytest.raises(RuntimeError):
            m._get_all_open_orders(AUTH)
    else:
        assert getattr(m, read)(AUTH)["status"] == "error"
