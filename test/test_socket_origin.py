"""Socket.IO accepts OpenAlgo's own origins and no other."""

import pytest

import cors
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


# A reverse proxy with `proxy_set_header Host $host` drops the port from Host, so on a
# non-default port the request alone no longer says where the page was served from.
PORTLESS = {"HTTP_HOST": "algo.lan"}


@pytest.mark.parametrize("origin", ["https://algo.lan:8443", "http://localhost:8080"])
def test_the_browsers_own_same_origin_mark_connects(origin):
    assert is_socket_origin_allowed(origin, PORTLESS | {"HTTP_SEC_FETCH_SITE": "same-origin"})


@pytest.mark.parametrize("site", ["same-site", "cross-site", "none", ""])
def test_any_other_fetch_site_mark_is_not_enough(site):
    environ = PORTLESS | {"HTTP_SEC_FETCH_SITE": site}
    assert not is_socket_origin_allowed("http://algo.lan:3000", environ)


@pytest.mark.parametrize(
    "host_server, origin",
    [
        ("http://algo.lan:8080", "http://algo.lan:8080"),
        ("http://algo.lan:8080/apps/openalgo/", "http://algo.lan:8080"),
        ("https://algo.lan:443", "https://algo.lan"),
        ("HTTPS://Algo.LAN:8443", "https://algo.lan:8443"),
    ],
)
def test_host_server_names_the_address_whatever_its_path_or_default_port(
    monkeypatch, host_server, origin
):
    monkeypatch.setenv("HOST_SERVER", host_server)
    assert is_socket_origin_allowed(origin, {"HTTP_HOST": "127.0.0.1:5000"})


@pytest.mark.parametrize(
    "origin", ["http://algo.lan:3000", "https://algo.lan:8080", "http://algo.lan"]
)
def test_host_server_admits_its_own_scheme_host_and_port_only(monkeypatch, origin):
    monkeypatch.setenv("HOST_SERVER", "http://algo.lan:8080")
    assert not is_socket_origin_allowed(origin, {"HTTP_HOST": "127.0.0.1:5000"})


def test_a_refusal_says_what_to_change(monkeypatch):
    warnings = []
    monkeypatch.setattr(cors.logger, "warning", lambda msg, *args: warnings.append(msg % args))
    assert not is_socket_origin_allowed("http://algo.lan:8080", PORTLESS)
    assert "http://algo.lan:8080" in warnings[0]
    assert "HOST_SERVER" in warnings[0]
