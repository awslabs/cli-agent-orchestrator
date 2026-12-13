"""Test processes never contact a developer's server on the default port."""

import socket

import pytest


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
@pytest.mark.parametrize("method", ["connect", "connect_ex"])
def test_default_cao_port_is_rejected(host, method):
    family = socket.AF_INET6 if host == "::1" else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            getattr(connection, method)((host, 9889))


def test_default_port_rejection_precedes_socket_address_validation():
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        with pytest.raises(AssertionError, match="Test isolation.*default loopback port 9889"):
            connection.connect(("127.0.0.1", 9889))
