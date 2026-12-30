"""Closing a /market socket releases what it held: Socket.IO hands the handler a reason."""

from flask import Flask

from blueprints import websocket_example as market
from extensions import socketio
from utils.socketio_error_handler import init_socketio_error_handling


def test_a_disconnect_drops_the_sockets_subscriptions(monkeypatch):
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="market-socket-test")
    socketio.init_app(app, async_mode="threading")
    init_socketio_error_handling(socketio)  # as app.py: it swallows the signature TypeError
    monkeypatch.setattr(market, "get_username_from_session", lambda: "trader")
    http = app.test_client()
    with http.session_transaction() as session:
        session["user"] = "trader"
    client = socketio.test_client(app, namespace="/market", flask_test_client=http)
    assert client.is_connected("/market")
    held = market.socketio_subscribers
    monkeypatch.setitem(held, next(iter(_market_sids(app))), {"SBIN"})

    client.disconnect(namespace="/market")

    assert held == {}


def _market_sids(app):
    return (sid for sid, _eio in socketio.server.manager.get_participants("/market", None))
