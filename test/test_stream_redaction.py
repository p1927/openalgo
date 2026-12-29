"""Error text is redacted on the three event boundaries: SSE responses, Socket.IO emits and proxy frames.
Every secret here is a fake sentinel."""

import asyncio
import json

import pytest
from flask import Flask, Response
from flask_socketio import SocketIO

from extensions import SerializedSocketIO
from utils.logging import redact_error_response, redact_frame

SENTINEL = "FAKESENTINEL0000abcd"
URL = f"https://vendor.invalid/v1?apikey={SENTINEL}"


@pytest.mark.parametrize("size", [1, 7, 4096])
def test_an_event_stream_is_redacted_however_it_is_chunked_and_still_closes(size):
    ok = f"data: {json.dumps({'type': 'delta', 'url': URL})}\n\n"
    raw = (
        ok
        + f"data: {json.dumps({'type': 'error', 'message': URL})}\n\n"
        + f"event: tool_failed\ndata: {URL}\n\n"
    )
    closed = []

    class Follower:
        def __iter__(self):
            return iter([raw[i : i + size] for i in range(0, len(raw), size)])

        def close(self):
            closed.append(True)

    app = Flask(__name__)
    app.after_request(redact_error_response)
    app.add_url_rule("/s", view_func=lambda: Response(Follower(), mimetype="text/event-stream"))
    response = app.test_client().get("/s")
    body = response.get_data(as_text=True)
    response.close()
    events = body.split("\n\n")
    assert events[0] + "\n\n" == ok  # data is untouched, byte for byte
    assert len(events) == 4 and not any(SENTINEL in event for event in events[1:])
    assert closed


def test_every_socketio_emit_passes_the_redactor(monkeypatch):
    sent = []
    monkeypatch.setattr(SocketIO, "emit", lambda self, event, *args, **kw: sent.append(args))
    socketio = SerializedSocketIO()
    socketio.emit("cache_loaded", {"status": "error", "message": URL})
    socketio.emit("master_contract_error", {"message": URL})
    socketio.emit("order_event", {"status": "success", "message": URL})
    assert SENTINEL not in json.dumps(sent[:2])
    assert sent[2] == ({"status": "success", "message": URL},)


def test_the_websocket_proxy_sends_error_text_redacted():
    from websocket_proxy.server import WebSocketProxy

    sent = []

    class Socket:
        async def send(self, text):
            sent.append(text)

    proxy = WebSocketProxy.__new__(WebSocketProxy)
    proxy.clients = {1: Socket()}
    asyncio.run(proxy.send_error(1, "BROKER_ERROR", f"failed: {URL}"))
    asyncio.run(proxy.send_message(1, {"type": "market_data", "symbol": "SHERRY", "ltp": 1.5}))
    assert SENTINEL not in sent[0] and json.loads(sent[0])["code"] == "BROKER_ERROR"
    assert sent[1] == redact_frame(sent[1]) and json.loads(sent[1])["ltp"] == 1.5
