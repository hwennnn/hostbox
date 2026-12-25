"""A port on this computer's loopback where a browser reaches an ssh:// host's
hostboxd through the client's tunnel, under the name hostboxd answers to."""

import re
import socket
from collections.abc import Callable
from contextlib import suppress
from threading import BoundedSemaphore, Thread
from time import monotonic

HEAD_BYTES = 64 * 1024
HEAD_SECONDS = 30
BODY_BYTES = 1024 * 1024
CARRIED = 32
SOCKET = re.compile(rb"(wss?://)[^/\s;]+(/v1/machines/)")


class Refused(Exception):
    """A status and what it says, answered here and sent nowhere."""


class Viewport:
    def __init__(self, dial: Callable[[], socket.socket], far: str) -> None:
        self.dial, self.far = dial, far.encode()
        self.room = BoundedSemaphore(CARRIED)
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.address = f"127.0.0.1:{self.listener.getsockname()[1]}"
        Thread(target=self.serve, daemon=True).start()

    def serve(self) -> None:
        while True:
            try:
                near, _ = self.listener.accept()
            except OSError:
                return
            if self.room.acquire(blocking=False):
                Thread(target=self.carry, args=(near,), daemon=True).start()
            else:
                near.close()

    def close(self) -> None:
        with suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()

    def carry(self, near: socket.socket) -> None:
        """One request a connection, read by one deadline, or a WebSocket, whose
        frames pass untouched once hostboxd answers its handshake 101."""
        try:
            with near, suppress(OSError, Refused):
                self.relay(near)
        finally:
            self.room.release()

    def relay(self, near: socket.socket) -> None:
        deadline = monotonic() + HEAD_SECONDS
        try:
            head, rest = read_head(near, deadline)
            sent, length, websocket = asked(head, self.address.encode(), self.far)
            while len(rest) < length:
                rest += received(near, deadline)
        except Refused as refusal:
            return near.sendall(said(*refusal.args))
        near.settimeout(None)
        try:
            far = self.dial()
        except OSError as cause:
            words = f"hostbox mcp could not reach the host: {cause}"
            return near.sendall(said("502 Bad Gateway", words))
        with far:
            far.sendall(sent + rest[:length])
            head, early = read_head(far)
            near.sendall(answered(head, self.address.encode()) + early)
            if websocket and head[9:13] == b"101 ":
                far.sendall(rest[length:])
                Thread(target=pump, args=(near, far), daemon=True).start()
            pump(far, near)


def received(sock: socket.socket, deadline: float | None) -> bytes:
    if deadline is not None:
        if (left := deadline - monotonic()) <= 0:
            raise TimeoutError("past the deadline")
        sock.settimeout(left)
    if not (data := sock.recv(65536)):
        raise ConnectionError("closed")
    return data


def read_head(sock: socket.socket, by: float | None = None) -> tuple[bytes, bytes]:
    seen = b""
    while b"\r\n\r\n" not in seen:
        if b"\n\n" in seen:
            raise Refused("400 Bad Request", "a head's lines end in CRLF")
        if len(seen) > HEAD_BYTES:
            raise ConnectionError("no HTTP head")
        seen += received(sock, by)
    head, _, rest = seen.partition(b"\r\n\r\n")
    if len(head) > HEAD_BYTES:  # the read that ended the head can pass the bound too
        raise ConnectionError("no HTTP head")
    return head, rest


def asked(head: bytes, here: bytes, far: bytes) -> tuple[bytes, int, bool]:
    """The head for hostboxd, its body's length, and whether it opens a WebSocket.
    Only this port's own Host and Origin pass, renamed to hostboxd's."""
    bad = "400 Bad Request"
    if b"\r" in head.replace(b"\r\n", b"") or b"\n" in head.replace(b"\r\n", b""):
        raise Refused(bad, "a head's lines end in CRLF")
    first, *fields = head.split(b"\r\n")
    seen: dict[bytes, bytes] = {}
    kept = [first]
    for field in fields:
        name, colon, value = field.partition(b":")
        if not colon or not name or name != name.strip():
            raise Refused(bad, "a header line is folded or has no name")
        name, value = name.lower(), value.strip()
        if name in seen and name in (b"host", b"origin", b"content-length"):
            raise Refused(bad, f"{name.decode()} is sent twice")
        seen[name] = value
        if name not in (b"host", b"origin", b"connection", b"upgrade"):
            kept.append(field)
    if b"transfer-encoding" in seen:
        raise Refused("501 Not Implemented", "send a body with Content-Length")
    host, length = seen.get(b"host", b"").lower(), seen.get(b"content-length", b"0")
    if host not in (here, b"localhost" + here[9:]):
        raise Refused("403 Forbidden", "hostbox mcp serves only its own address")
    if seen.get(b"origin", b"http://" + host) != b"http://" + host:
        raise Refused("403 Forbidden", "hostbox mcp takes no request from another page")
    if not length.isdigit() or len(length) > 7 or int(length) > BODY_BYTES:
        raise Refused(bad, "Content-Length is a number of bytes up to 1 MiB")
    origin = [b"Origin: http://" + far] if b"origin" in seen else []
    kept[1:1] = [b"Host: " + far, *origin]
    tokens = seen.get(b"connection", b"").lower().replace(b" ", b"").split(b",")
    upgrade = seen.get(b"upgrade", b"").lower()
    websocket = b"upgrade" in tokens and upgrade == b"websocket"
    ends = [b"Connection: Upgrade", b"Upgrade: websocket"]
    kept += ends if websocket else [b"Connection: close"]
    return b"\r\n".join(kept) + b"\r\n\r\n", int(length), websocket


def answered(head: bytes, here: bytes) -> bytes:
    """The viewer's policy names the screen's socket at this port."""
    first, *fields = head.split(b"\r\n")
    for i, field in enumerate(fields):
        if field.lower().startswith(b"content-security-policy:"):
            fields[i] = SOCKET.sub(rb"\g<1>" + here + rb"\g<2>", field)
    return b"\r\n".join([first, *fields]) + b"\r\n\r\n"


def said(status: str, words: str) -> bytes:
    body = f"{words}\n".encode()
    head = f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
    head += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
    return head.encode() + body


def pump(source: socket.socket, sink: socket.socket) -> None:
    with suppress(OSError):
        while data := source.recv(65536):
            sink.sendall(data)
        sink.shutdown(socket.SHUT_WR)
