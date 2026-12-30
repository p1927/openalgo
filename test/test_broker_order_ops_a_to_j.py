"""Order operations of brokers aliceblue to jainamxts: a refusal or an unread book is never a success."""

import importlib
import json

import httpx
import pytest

import restx_api  # noqa: F401
# isort: split

XTS = ["compositedge", "iifl", "jainamxts", "ibulls", "fivepaisaxts"]

UNREAD = {
    "aliceblue": {"stat": "Not_Ok", "emsg": "EC915"},
    "angel": {"status": False, "message": "Invalid Token", "data": None},
    "arrow": {"status": "error", "message": "no session"},
    "compositedge": {"type": "error", "description": "Invalid Token", "result": {}},
    "definedge": {"stat": "Not_Ok", "emsg": "Session Expired"},
    "dhan": {"errorType": "Invalid_Authentication", "errorCode": "DH-901"},
    "dhan_sandbox": {"errorType": "Invalid_Authentication", "errorCode": "DH-901"},
    "firstock": {"status": "failed", "error": "Request timeout - please try again"},
    "fivepaisa": {"head": {"statusDescription": "Invalid Token"}, "body": {"OrderBookDetail": None}},
    "fivepaisaxts": {"type": "error", "description": "Invalid Token"},
    "flattrade": {"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"},
    "fyers": {"s": "error", "message": "token expired"},
    "hdfcsecurities": {"error": "invalid credentials"},
    "hdfcsky": {"error": "invalid credentials"},
    "ibulls": {"type": "error", "description": "Invalid Token", "result": {}},
    "iifl": {"type": "error", "description": "Invalid Token", "result": {}},
    "iiflcapital": {"status": "error", "message": "Invalid session"},
    "jainamxts": {"type": "error", "description": "Invalid Token", "result": {}},
}


def api(name):
    return importlib.import_module(f"broker.{name}.api.order_api")


@pytest.mark.parametrize("name", sorted(UNREAD))
def test_cancel_all_on_an_unread_book_is_not_a_success(monkeypatch, name):
    m = api(name)
    monkeypatch.setattr(m, "get_order_book", lambda auth: UNREAD[name])
    if name in ("hdfcsecurities", "hdfcsky"):
        monkeypatch.setattr(m, "_request", lambda *a, **k: UNREAD[name], raising=False)
    with pytest.raises((RuntimeError, ValueError)):  # either one the service reports
        m.cancel_all_orders_api({}, "a:::b:::c")


@pytest.mark.parametrize(
    "name", sorted(set(UNREAD) - {"arrow", "dhan", "hdfcsecurities", "hdfcsky", "iiflcapital", "flattrade"})
)
def test_an_unread_order_book_is_not_shown_as_empty(name):
    mapping = importlib.import_module(f"broker.{name}.mapping.order_data")
    with pytest.raises(ValueError):
        mapping.map_order_data(dict(UNREAD[name]))


def test_flattrade_marks_a_failed_book_but_not_an_empty_one(monkeypatch):
    m = api("flattrade")
    for reader in (m.get_order_book, m.get_trade_book):
        monkeypatch.setattr(m, "get_api_response", lambda *a, **k: dict(UNREAD["flattrade"]))
        assert reader("t")["status"] == "error"
        monkeypatch.setattr(m, "get_api_response", lambda *a, **k: {"stat": "Not_Ok", "emsg": "no data"})
        assert "status" not in reader("t")
        assert m.cancel_all_orders_api({}, "t") == ([], [])


# name, field with the status, field with the id, statuses still working, the book around rows
OPEN = [
    ("aliceblue", "Status", "Nstordno", ["open", "new", "replaced", "trigger_pending", "trigger pending"], list),
    ("angel", "status", "orderid", ["open", "open pending", "modify pending", "trigger pending"],
     lambda rows: {"status": True, "data": rows}),
    ("dhan", "orderStatus", "orderId", ["PENDING", "TRIGGER_PENDING", "TRANSIT", "PART_TRADED"], list),
    ("dhan_sandbox", "orderStatus", "orderId", ["PENDING", "PART_TRADED"], list),
    ("firstock", "status", "orderNumber", ["OPEN", "PENDING", "TRIGGER PENDING", "TRIGGER_PENDING"],
     lambda rows: {"status": "success", "data": rows}),
    ("fivepaisa", "OrderStatus", "BrokerOrderId", ["Pending", "Modified", "Placed", "AH Placed", "Xmitted"],
     lambda rows: {"body": {"OrderBookDetail": rows}}),
] + [
    (name, "OrderStatus", "AppOrderID",
     ["New", "Open", "Replaced", "PartiallyFilled", "PendingNew", "PendingReplace"],
     lambda rows: {"type": "success", "result": rows})
    for name in XTS
]


@pytest.mark.parametrize("name,status,key,working,book", OPEN, ids=[o[0] for o in OPEN])
def test_cancel_all_reaches_every_working_status(monkeypatch, name, status, key, working, book):
    m = api(name)
    rows = [{key: str(i), status: s} for i, s in enumerate(working)]
    rows.append({key: "99", status: "Cancelled"})
    monkeypatch.setattr(m, "get_order_book", lambda auth: book(rows))
    monkeypatch.setattr(m, "cancel_order", lambda orderid, auth: ({}, 200))
    if hasattr(m, "time"):
        monkeypatch.setattr(m.time, "sleep", lambda s: None)
    cancelled, failed = m.cancel_all_orders_api({}, "t")
    assert [str(o) for o in cancelled] == [str(i) for i in range(len(working))] and not failed


class Client:
    """Every verb answers the same reply."""

    def __init__(self, body, status=200):
        def reply(*a, **k):
            response = httpx.Response(
                status, content=json.dumps(body), request=httpx.Request("GET", "http://x")
            )
            response.status = status  # the pacers' wrappers set it
            return response

        self.reply = reply
        self.get = self.post = self.put = self.patch = self.delete = self.request = self.reply


MODIFY = {
    "orderid": "1", "symbol": "SBIN", "exchange": "NSE", "action": "BUY", "product": "MIS",
    "pricetype": "LIMIT", "price": "10", "quantity": "1", "trigger_price": "0",
    "disclosed_quantity": "0",
}

REFUSED = {
    "aliceblue": {"status": "Not_Ok", "message": "EC912"},
    "angel": {"status": False, "message": "Order not found"},
    "compositedge": {"type": "error", "description": "Order not found"},
    "iifl": {"type": "error", "description": "Order not found"},
    "jainamxts": {"type": "error", "description": "Order not found"},
    "ibulls": {"type": "error", "description": "Order not found"},
    "dhan": {"errorType": "Order_Error", "errorCode": "DH-906", "orderId": ""},
    "dhan_sandbox": {"errorType": "Order_Error", "errorCode": "DH-906"},
    "flattrade": {"stat": "Not_Ok", "emsg": "Order not found"},
    "fyers": {"s": "error", "message": "Order not found"},
    "indmoney": {"status": "failure", "error": {"msg": "Order not found"}},
}


def wired(monkeypatch, name, body):
    m = api(name)
    monkeypatch.setenv("BROKER_API_KEY", "USER01:::CLIENT01:::CODE01")
    monkeypatch.setattr(m, "get_httpx_client", lambda: Client(body))
    monkeypatch.setattr(m, "get_token", lambda s, e: "1", raising=False)
    monkeypatch.setattr(m, "get_br_symbol", lambda s, e: s, raising=False)
    monkeypatch.setattr(m, "rate_limited_request", lambda c, meth, url, **k: c.request(), raising=False)
    monkeypatch.setattr(m, "_is_smart_order", lambda *a: False, raising=False)
    monkeypatch.setattr(m, "_order_segment", lambda *a: "EQUITY", raising=False)
    monkeypatch.setattr(m, "_get_dhan_client_id", lambda: "1", raising=False)
    if name == "ibulls":
        monkeypatch.setattr(m, "transform_modify_order_data", lambda *a, **k: {})
    return m


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_refused_cancel_or_modify_is_not_a_success(monkeypatch, name):
    m = wired(monkeypatch, name, REFUSED[name])
    assert m.cancel_order("1", "a:::b:::c")[1] != 200
    if name != "dhan":  # its modify raises on a refusal, which the service reports
        assert m.modify_order(dict(MODIFY), "a:::b:::c")[1] != 200


@pytest.mark.parametrize("name", XTS)
def test_an_xts_success_is_a_success(monkeypatch, name):
    m = wired(monkeypatch, name, {"type": "success", "result": {"AppOrderID": 11001263160000030116}})
    assert m.cancel_order("1", "t")[1] == 200
    response, status = m.modify_order(dict(MODIFY), "t")
    assert (status, response["orderid"]) == (200, "11001263160000030116")


def test_definedge_modify_looks_up_a_hyphenated_symbol(monkeypatch):
    import database.token_db as token_db
    from broker.definedge.mapping.transform_data import transform_modify_order_data

    monkeypatch.setattr(token_db, "get_br_symbol", lambda s, e: f"{s}-EQ")
    sent = transform_modify_order_data(dict(MODIFY, symbol="BAJAJ-AUTO"), "1")
    assert sent["tradingsymbol"] == "BAJAJ-AUTO-EQ"
