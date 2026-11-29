"""A port the tests pick for a child process stays theirs until the child binds it."""
import errno
import socket

import pytest

from tests.harness import free_port


def test_a_free_port_is_withheld_from_other_binds():
    """The kernel's search for a port (``bind`` to 0, a client's ``connect``)
    skips a port with an owner, which a plain ``bind`` to it reveals."""
    port = free_port()
    with socket.socket() as other, pytest.raises(OSError) as refused:
        other.bind(('127.0.0.1', port))
    assert refused.value.errno == errno.EADDRINUSE


def test_a_free_port_serves_a_listener_that_reuses_addresses():
    """Every BlackBull listener sets SO_REUSEADDR, so the child can take it."""
    port = free_port()
    with socket.socket() as child:
        child.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        child.bind(('127.0.0.1', port))
        child.listen()
        with socket.create_connection(('127.0.0.1', port), timeout=2):
            pass


def test_nothing_answers_on_a_free_port():
    with pytest.raises(ConnectionRefusedError):
        socket.create_connection(('127.0.0.1', free_port()), timeout=2).close()
