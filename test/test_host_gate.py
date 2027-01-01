"""A loopback-bound web app and WebSocket proxy refuse a foreign Host header (DNS rebinding).

The allow-list itself is the monorepo's and is tested there; a standalone checkout has none, so a fake
stands in here and this file checks the wiring.
"""

import asyncio

import pytest

from utils import host_gate


@pytest.fixture(autouse=True)
def fake_rule(monkeypatch):
    monkeypatch.setattr(host_gate, "_rule", lambda host, urls: host.startswith("localhost"))
    monkeypatch.delenv("NGROK_ALLOW", raising=False)
    monkeypatch.setenv("FLASK_HOST_IP", "127.0.0.1")


def _get(host):
    seen = []

    def inner(environ, start_response):
        start_response("200 OK", [])
        return [b"ok"]

    body = host_gate.host_gate_wsgi(inner)({"HTTP_HOST": host}, lambda status, headers: seen.append(status))
    return seen[0], b"".join(body)


def test_web_app_refuses_a_foreign_host():
    assert _get("rebind.evil.example:5001")[0].startswith("403")
    assert _get("localhost:5001") == ("200 OK", b"ok")


def test_web_app_on_a_lan_bind_is_left_alone(monkeypatch):
    monkeypatch.setenv("FLASK_HOST_IP", "0.0.0.0")
    assert _get("rebind.evil.example:5001") == ("200 OK", b"ok")


def test_websocket_proxy_refuses_a_foreign_host():
    websockets = pytest.importorskip("websockets")
    from websocket_proxy.server import WebSocketProxy

    async def echo(connection):
        await connection.send("hello")

    async def run():
        proxy = WebSocketProxy.__new__(WebSocketProxy)
        proxy.host = "127.0.0.1"
        async with websockets.serve(echo, "127.0.0.1", 0, process_request=proxy._refuse_foreign_host) as server:
            port = server.sockets[0].getsockname()[1]
            async with websockets.connect(f"ws://localhost:{port}") as client:
                assert await client.recv() == "hello"
            with pytest.raises(websockets.exceptions.InvalidStatus) as refused:
                async with websockets.connect(
                    f"ws://rebind.evil.example:{port}", host="127.0.0.1", port=port
                ):
                    pass
            assert refused.value.response.status_code == 403

    asyncio.run(run())


def test_the_server_is_started_with_the_gate():
    import inspect

    from websocket_proxy.server import WebSocketProxy

    assert "process_request=self._refuse_foreign_host" in inspect.getsource(WebSocketProxy.start)


def test_refusal_names_the_host_and_the_setting():
    status, body = _get("rebind.evil.example:5001")
    assert status.startswith("403")
    assert b"rebind.evil.example" in body and b"TRADE_ALLOWED_HOSTS" in body
