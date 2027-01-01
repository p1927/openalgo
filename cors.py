# cors.py

import os
from urllib.parse import urlsplit

from flask_cors import CORS

from utils.logging import get_logger

logger = get_logger(__name__)


def is_cors_enabled():
    """Return whether cross-origin access is explicitly enabled."""
    return os.getenv("CORS_ENABLED", "FALSE").upper() == "TRUE"


def get_cors_config():
    """
    Get CORS configuration from environment variables.
    Returns a dictionary with CORS configuration options.
    """
    allowed_origins = os.getenv("CORS_ALLOWED_ORIGINS", "")
    origins = [origin.strip() for origin in allowed_origins.split(",") if origin.strip()]
    cors_config = {"origins": origins}

    # Get allowed methods
    allowed_methods = os.getenv("CORS_ALLOWED_METHODS")
    if allowed_methods:
        cors_config["methods"] = [method.strip() for method in allowed_methods.split(",")]

    # Get allowed headers
    allowed_headers = os.getenv("CORS_ALLOWED_HEADERS")
    if allowed_headers:
        cors_config["allow_headers"] = [header.strip() for header in allowed_headers.split(",")]

    # Get exposed headers
    exposed_headers = os.getenv("CORS_EXPOSED_HEADERS")
    if exposed_headers:
        cors_config["expose_headers"] = [header.strip() for header in exposed_headers.split(",")]

    # Check if credentials are allowed
    credentials = os.getenv("CORS_ALLOW_CREDENTIALS", "FALSE").upper() == "TRUE"
    if credentials:
        cors_config["supports_credentials"] = True

    # Max age for preflight requests
    max_age = os.getenv("CORS_MAX_AGE")
    if max_age and max_age.isdigit():
        cors_config["max_age"] = int(max_age)

    return cors_config


def _host_of(url):
    """``host:port`` of a URL, lower case, without the scheme's default port."""
    parts = urlsplit(url.strip())
    default = {"http": ":80", "https": ":443"}.get(parts.scheme, "")
    return parts.netloc.lower().removesuffix(default) if default else parts.netloc.lower()


def is_socket_origin_allowed(origin, environ):
    """Whether a Socket.IO handshake sent from ``origin`` may go ahead.

    The connection carries the trader's session cookie and receives order events,
    so only OpenAlgo's own pages may open it. Any one of these names such a page:
    the browser's own ``Sec-Fetch-Site: same-origin`` mark (sent over https and on
    localhost); the address the request was sent to (``Host``, or
    ``X-Forwarded-Host`` behind a proxy, which covers loopback, LAN and tunnel
    addresses); ``HOST_SERVER``; and ``CORS_ALLOWED_ORIGINS`` when CORS is on. A
    browser sets these on its own and another site cannot forge them. Clients that
    send no ``Origin`` are not asked.

    For the request's address the host and port are compared, not the scheme: a
    proxy that ends TLS without ``X-Forwarded-Proto`` shows the app ``http`` for an
    ``https`` page. A configured address is compared with its scheme; its path is
    ignored, because an origin has none.
    """
    if not origin or environ.get("HTTP_SEC_FETCH_SITE") == "same-origin":
        return True
    host = _host_of(origin)
    scheme = urlsplit(origin).scheme
    asked_for = [environ.get("HTTP_HOST", "")]
    asked_for += environ.get("HTTP_X_FORWARDED_HOST", "").split(",")[:1]
    asked_for = [_host_of(f"{scheme}://{name.strip()}") for name in asked_for if name.strip()]
    configured = [os.getenv("HOST_SERVER", "")]
    if is_cors_enabled():
        configured += get_cors_config()["origins"]
    if host and (
        host in asked_for
        or (scheme, host) in [(urlsplit(url.strip()).scheme, _host_of(url)) for url in configured]
    ):
        return True
    logger.warning(
        "Live updates refused for a page opened at %r: OpenAlgo does not know that address. "
        "Set HOST_SERVER to it and restart OpenAlgo, or make the reverse proxy send "
        "'proxy_set_header Host $http_host;'.",
        origin,
    )
    return False


def init_cors(app):
    """Apply one CORS policy to the API extension and blueprint decorators."""
    enabled = is_cors_enabled()
    cors_config = get_cors_config() if enabled else {"origins": []}
    # @cross_origin() reads app.config independently of the API extension.
    # An empty origin list also keeps its automatic OPTIONS handling fail-closed.
    app.config.update({f"CORS_{key.upper()}": value for key, value in cors_config.items()})

    if not enabled:
        logger.debug("CORS is disabled")
        return

    if cors_config["origins"]:
        logger.debug("CORS enabled for origins: %s", ", ".join(cors_config["origins"]))
    else:
        logger.warning(
            "CORS is enabled but no allowed origins are configured; denying cross-origin requests"
        )

    CORS(app, resources={r"/api/*": cors_config})
