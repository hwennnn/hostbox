import socket
import time
from contextlib import suppress
from threading import Thread

import pytest

from hostbox.client import viewport as vp
from hostbox.client.viewport import Viewport, read_head

FRAMES = b"\x81\x05hello\n\x00\xff\r\n\r\n"
FAR = "127.0.0.1:8817"


def far_end(heard: list) -> socket.socket:
    """Stands in for hostboxd behind the tunnel: answers an upgrade, then echoes."""
    near, far = socket.socketpair()

    def answer() -> None:
        with far:
            head, rest = read_head(far)
            heard.append(head)
            far.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                        b"Content-Security-Policy: connect-src 'self' "
                        b"ws://127.0.0.1:8817/v1/machines/m_1/vnc\r\n\r\n" + rest)
            while data := far.recv(65536):
                far.sendall(data)

    Thread(target=answer, daemon=True).start()
    return near


def recorder(fars: list, answer: bytes = b"HTTP/1.1 200 OK\r\n\r\n"):
    """A hostboxd whose answer already waits; read() gives what it was sent."""
    def dial() -> socket.socket:
        near, far = socket.socketpair()
        far.sendall(answer)
        far.shutdown(socket.SHUT_WR)
        fars.append(far)
        return near
    return dial


def read(sock: socket.socket) -> bytes:
    sock.settimeout(5)
    got = b""
    while data := sock.recv(65536):
        got += data
    return got


def dialed(viewport: Viewport) -> socket.socket:
    return socket.create_connection(("127.0.0.1", int(viewport.address[10:])))


def exchange(viewport: Viewport, sent: bytes = b"") -> bytes:
    with dialed(viewport) as browser:
        browser.sendall(sent or f"GET / HTTP/1.1\r\nHost: {viewport.address}\r\n\r\n"
                        .encode())
        return read(browser)


def test_a_websocket_passes_untouched_after_its_head_names_hostboxd():
    heard = []
    viewport = Viewport(lambda: far_end(heard), FAR)
    here = viewport.address
    with dialed(viewport) as browser:
        browser.sendall(
            f"GET /v1/machines/m_1/vnc HTTP/1.1\r\nHost: {here}\r\n"
            f"Origin: http://{here}\r\nConnection: Upgrade\r\n"
            "Upgrade: websocket\r\n\r\n".encode() + FRAMES[:4]
        )
        head, got = read_head(browser)
        browser.sendall(FRAMES[4:])
        while len(got) < len(FRAMES):
            got += browser.recv(65536)
    assert heard == [b"GET /v1/machines/m_1/vnc HTTP/1.1\r\nHost: 127.0.0.1:8817\r\n"
                     b"Origin: http://127.0.0.1:8817\r\nConnection: Upgrade\r\n"
                     b"Upgrade: websocket"]
    assert f"ws://{here}/v1/machines/m_1/vnc".encode() in head
    assert got == FRAMES
    viewport.close()


@pytest.mark.parametrize("fields, answer, heard", [
    ("Host: localhost:{port}\r\nOrigin: http://localhost:{port}\r\nConnection: "
     "keep-alive\r\nContent-Length: 2\r\n\r\n{{}}", b"200 OK", b"Origin: http://"
     b"127.0.0.1:8817\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"),
    ("Host: {here}\r\nConnection: Upgrade\r\n\r\n", b"101 Switching",
     b"Connection: close\r\n\r\n"),
])
def test_one_request_goes_with_its_body_and_nothing_after_unless_a_websocket(
        fields, answer, heard):
    fars = []
    viewport = Viewport(recorder(fars, b"HTTP/1.1 " + answer + b"\r\n\r\n"), FAR)
    names = {"here": viewport.address, "port": viewport.address[10:]}
    asked = "POST / HTTP/1.1\r\n" + fields.format(**names)
    asked += f"GET /v1/tokens HTTP/1.1\r\nHost: {FAR}\r\n\r\n"
    said = exchange(viewport, asked.encode())
    assert said.startswith(b"HTTP/1.1 " + answer)
    assert read(fars[0]) == b"POST / HTTP/1.1\r\nHost: 127.0.0.1:8817\r\n" + heard
    viewport.close()


@pytest.mark.parametrize("fields, status", [
    ("Host: {far}\r\n", b"403"),
    ("Host: evil.example\r\n", b"403"),
    ("Host: 127.0.0.1:1\r\n", b"403"),
    ("Host: {here}\r\nOrigin: http://{far}\r\n", b"403"),
    ("Host: {here}\r\nOrigin: https://{here}\r\n", b"403"),
    ("Host: {here}\r\nOrigin: http://localhost:{port}\r\n", b"403"),
    ("Host: {here}\r\nOrigin: null\r\n", b"403"),
    ("Host: {here}\r\nHost: {here}\r\n", b"400"),
    ("Host: {here}\r\nOrigin: http://{here}\r\nOrigin: http://{here}\r\n", b"400"),
    ("Host: {here}\r\nContent-Length: 1\r\nContent-Length: 1\r\n", b"400"),
    ("Host: {here}\r\nX-A: 1\r\n  folded\r\n", b"400"),
    ("Host: {here}\r\nTransfer-Encoding: chunked\r\n", b"501"),
    ("Host: {here}\r\nContent-Length: -1\r\n", b"400"),
    ("Host: {here}\n", b"400"),
    ("Host: {here}\r\nContent-Length: 1048577\r\n", b"400"),
    ("Host: {here}\r\nContent-Length: " + "9" * 5000 + "\r\n", b"400"),
])
def test_a_foreign_or_ambiguous_head_is_refused_before_upstream(fields, status):
    fars = []
    viewport = Viewport(recorder(fars), FAR)
    names = {"far": FAR, "here": viewport.address, "port": viewport.address[10:]}
    head = "POST /v1/session HTTP/1.1\r\n" + fields.format(**names)
    head += "\r\n" if head.endswith("\r\n") else "\n"
    assert exchange(viewport, head.encode()).startswith(b"HTTP/1.1 " + status + b" ")
    assert fars == []
    viewport.close()


@pytest.mark.parametrize("tail", ["X: ", "Content-Length: 60\r\n\r\n"])
def test_a_slow_head_or_body_has_one_deadline_not_one_per_read(monkeypatch, tail):
    monkeypatch.setattr(vp, "HEAD_SECONDS", 0.6)
    fars = []
    viewport = Viewport(recorder(fars), FAR)
    began = time.monotonic()
    with dialed(viewport) as browser, suppress(OSError):
        browser.sendall(f"POST / HTTP/1.1\r\nHost: {viewport.address}\r\n{tail}"
                        .encode())
        for _ in range(60):
            time.sleep(0.05)
            browser.send(b"a")
    assert time.monotonic() - began < 2
    assert fars == []
    viewport.close()


def test_connections_past_the_bound_close_at_accept():
    fars = []
    viewport = Viewport(recorder(fars), FAR)
    held = [dialed(viewport) for _ in range(vp.CARRIED)]
    with dialed(viewport) as over:
        over.settimeout(5)
        assert over.recv(1) == b""
    held.pop().close()
    time.sleep(0.2)
    assert exchange(viewport).startswith(b"HTTP/1.1 200 ")
    for sock in held:
        sock.close()
    viewport.close()


def test_a_tunnel_that_cannot_open_is_said_to_the_browser():
    def refused() -> socket.socket:
        raise ConnectionError("ssh to host: No route to host")

    viewport = Viewport(refused, FAR)
    said = exchange(viewport)
    assert said.startswith(b"HTTP/1.1 502 ")
    assert said.endswith(b"could not reach the host: ssh to host: No route to host\n")
    viewport.close()


def test_a_head_past_the_bound_is_dropped_though_one_read_ends_it(monkeypatch):
    long = b"GET / HTTP/1.1\r\nX: " + b"a" * vp.HEAD_BYTES
    chunks = [long, b"b" * 9000 + b"\r\n\r\n"]
    monkeypatch.setattr(vp, "received", lambda sock, by: chunks.pop(0))
    with pytest.raises(ConnectionError):
        read_head(None)
