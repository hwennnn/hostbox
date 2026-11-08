import socket

from hostbox.daemon import listen


def test_an_accepted_connection_does_not_wait_for_the_clients_ack():
    """Without this, Linux holds each response's body 40 ms for a delayed ACK."""
    with listen("127.0.0.1", 0) as listener:
        with socket.create_connection(listener.getsockname()):
            accepted, _ = listener.accept()
            with accepted:
                held = accepted.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
    assert held != 0
