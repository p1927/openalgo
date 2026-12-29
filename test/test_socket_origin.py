"""Socket.IO accepts OpenAlgo's own origins and no other."""

import pytest

from cors import is_socket_origin_allowed


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setenv("HOST_SERVER", "https://algo.example.com")
    monkeypatch.setenv("CORS_ENABLED", "FALSE")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://dash.example:3000")


@pytest.mark.parametrize(
    "origin, environ",
    [
        ("http://127.0.0.1:5000", {"HTTP_HOST": "127.0.0.1:5000"}),
        ("http://localhost:5890", {"HTTP_HOST": "localhost:5890"}),  # Vite dev proxy
        ("http://192.168.1.20:5000", {"HTTP_HOST": "192.168.1.20:5000"}),
        ("https://abc.ngrok.app", {"HTTP_HOST": "abc.ngrok.app:443"}),  # TLS ended upstream
        (
            "https://t.example",
            {"HTTP_HOST": "127.0.0.1:5000", "HTTP_X_FORWARDED_HOST": "t.example"},
        ),
        ("https://algo.example.com", {"HTTP_HOST": "127.0.0.1:5000"}),  # HOST_SERVER
        (None, {"HTTP_HOST": "127.0.0.1:5000"}),
    ],
)
def test_own_origins_connect(origin, environ):
    assert is_socket_origin_allowed(origin, environ)


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.1:3000",
        "http://localhost:5000",
        "https://evil.example",
        "https://algo.example.com.evil.example",
        "http://dash.example:3000",
        "null",
    ],
)
def test_other_origins_are_refused(origin):
    assert not is_socket_origin_allowed(origin, {"HTTP_HOST": "127.0.0.1:5000"})


def test_a_cors_origin_connects_when_cors_is_on(monkeypatch):
    monkeypatch.setenv("CORS_ENABLED", "TRUE")
    environ = {"HTTP_HOST": "127.0.0.1:5000"}
    assert is_socket_origin_allowed("http://dash.example:3000", environ)


def test_the_server_uses_this_rule():
    from extensions import socketio

    assert socketio.server_options["cors_allowed_origins"] is is_socket_origin_allowed
