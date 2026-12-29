"""The suite refuses every host past this machine, with no fixture asked for."""

import errno
import os
import socket

import pytest


def test_a_broker_host_is_not_looked_up() -> None:
    with pytest.raises(socket.gaierror, match="tests do not reach the network"):
        socket.getaddrinfo("api.kite.trade", 443)


def test_an_address_past_this_machine_is_not_connected_to() -> None:
    with socket.socket() as sock:
        with pytest.raises(OSError, match="tests do not reach the network"):
            sock.connect(("192.0.2.1", 443))
        assert sock.connect_ex(("192.0.2.1", 443)) != 0


def test_no_proxy_can_carry_a_request_out() -> None:
    proxies = {"http_proxy", "https_proxy", "all_proxy"}

    assert not [name for name in os.environ if name.lower() in proxies]


def test_the_refusal_is_still_there_after_earlier_tests() -> None:
    with socket.socket() as sock:
        assert sock.connect_ex(("192.0.2.1", 443)) == errno.ENETUNREACH
