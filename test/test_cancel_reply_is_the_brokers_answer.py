"""A cancel or modify is done only when the reply is the broker saying so: taken as done while the order still
rests, it lets a second exit go out."""

import importlib
import json

import pytest

HTML = "<html><body>Service temporarily unavailable</body></html>"
ENVELOPES = [
    '{"status": "error", "message": "no"}',
    '{"status": "failure"}',
    '{"errorCode": "DH-906"}',
    '{"error": "Unauthorized"}',
]


class _Reply:
    def __init__(self, status_code: int, text: str) -> None:
        self.status_code, self.text = status_code, text

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _Client:
    def __init__(self, reply: _Reply) -> None:
        self.reply = reply

    def delete(self, *a, **k):
        return self.reply

    post = put = patch = delete


def _body(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return {"raw": text}


def _cancel(monkeypatch, broker: str, status: int, text: str):
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    reply = _Reply(status, text)
    if hasattr(api, "get_httpx_client"):
        monkeypatch.setattr(api, "get_httpx_client", lambda: _Client(reply))
    if broker == "arrow":
        monkeypatch.setattr(api, "get_arrow_headers", lambda *a, **k: {})
    if broker == "nubra":
        monkeypatch.setattr(api, "get_nubra_headers", lambda *a, **k: {})
        monkeypatch.setattr(api, "get_base_url", lambda: "http://fake")
    if broker == "alpaca":
        monkeypatch.setattr(api, "alpaca_request", lambda *a, **k: (status, _body(text) if text else {}))
        monkeypatch.setattr(api, "_trade_url", lambda path: path)
    if broker == "sahi":
        monkeypatch.setattr(api, "_call", lambda *a, **k: (status, _body(text) if text else {}))
    return api.cancel_order("123", "token")[0]["status"]


BROKERS = ["arrow", "alpaca", "sahi", "dhan", "nubra", "angel"]
REAL_SUCCESS = {
    "arrow": (200, '{"status": "success", "data": {"orderNo": "123"}}'),
    "alpaca": (204, ""),
    "sahi": (200, '{"order_id": "123", "status": "cancelled"}'),
    "dhan": (200, '{"orderId": "123", "orderStatus": "CANCELLED"}'),
    "nubra": (200, '{"message": "cancel request pushed"}'),
    "angel": (200, '{"status": true, "message": "SUCCESS", "data": {"orderid": "123"}}'),
}


@pytest.mark.parametrize("broker", BROKERS)
def test_a_real_confirmation_is_still_a_success(monkeypatch, broker):
    assert _cancel(monkeypatch, broker, *REAL_SUCCESS[broker]) == "success"


@pytest.mark.parametrize(
    "text", [HTML, *ENVELOPES], ids=["html", "status-error", "failure", "errorCode", "error"]
)
@pytest.mark.parametrize("broker", BROKERS)
def test_anything_else_on_a_200_is_not_a_cancel(monkeypatch, broker, text):
    try:
        outcome = _cancel(monkeypatch, broker, 200, text)
    except (ValueError, RuntimeError):
        return  # raised: the caller treats it as not done
    assert outcome == "error"


def test_angels_401_with_a_text_status_is_not_a_cancel(monkeypatch):
    assert (
        _cancel(monkeypatch, "angel", 401, '{"status": "error", "message": "Invalid Token"}')
        == "error"
    )


def test_arrows_plain_text_ack_is_a_success(monkeypatch):
    assert _cancel(monkeypatch, "arrow", 200, '"order cancellation request accepted"') == "success"
    assert _cancel(monkeypatch, "arrow", 200, "order cancellation request accepted") == "success"


@pytest.mark.parametrize("text", [HTML, *ENVELOPES])
@pytest.mark.parametrize("broker", ["nubra", "sahi"])
def test_anything_else_on_a_200_is_not_a_modify(monkeypatch, broker, text):
    api = importlib.import_module(f"broker.{broker}.api.order_api")
    monkeypatch.setattr(api, "transform_modify_order_data", lambda *a, **k: {})
    if broker == "nubra":
        monkeypatch.setattr(api, "get_httpx_client", lambda: _Client(_Reply(200, text)))
        monkeypatch.setattr(api, "get_nubra_headers", lambda *a, **k: {})
        monkeypatch.setattr(api, "get_base_url", lambda: "http://fake")
    else:
        monkeypatch.setattr(api, "_call", lambda *a, **k: (200, _body(text)))
    assert api.modify_order({"orderid": "123"}, "token")[0]["status"] == "error"
