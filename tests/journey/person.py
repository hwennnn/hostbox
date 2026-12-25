"""A person at the viewer page, on the standard library alone: signs in with a watch
link, opens the screen through hostboxd's relay as the page does, takes control,
sends keys and clicks as RFB, and hands back. It asks for updates as screen.js does,
ZRLE first and no sooner than 100 ms after the last ask, and inflates each rectangle."""

import base64
import http.client
import json
import os
import socket
import struct
import time
import uuid
import zlib
from http.cookies import SimpleCookie
from urllib.parse import urlsplit

GAP = 0.1  # screen.js asks again no sooner than this after its last ask
ENCODINGS = (16, 0, 1, -223)  # ZRLE, raw, CopyRect, DesktopSize, as screen.js offers
JSON = "application/json"


class Person:
    def __init__(self, link: str):
        url = urlsplit(link)
        self.host, self.port, self.page = url.hostname, url.port or 80, url.path
        self.base, self.code = f"{url.scheme}://{url.netloc}", url.fragment
        self.machine, self.cookie = self.page.split("/")[2], ""

    def ask(self, method: str, path: str, body=None) -> tuple[int, dict | str]:
        sent = {"Origin": self.base, "Cookie": self.cookie, "Content-Type": JSON}
        sent |= {"Idempotency-Key": str(uuid.uuid4())} if method == "POST" else {}
        link = http.client.HTTPConnection(self.host, self.port, timeout=60)
        try:
            link.request(method, path, body and json.dumps(body), sent)
            answer = link.getresponse()
            got = answer.read()
        finally:
            link.close()
        kept = SimpleCookie(answer.headers.get("Set-Cookie", ""))
        self.cookie = "; ".join(f"{k}={v.value}" for k, v in kept.items()) or (
            self.cookie)
        read = JSON in answer.headers.get("Content-Type", "") and got
        return answer.status, json.loads(got) if read else got.decode()

    def sign_in(self):
        assert (said := self.ask("GET", self.page))[0] == 200, f"the page: {said}"
        said = self.ask("POST", "/v1/session", {"code": self.code})
        assert said[0] == 204 and self.cookie, f"its code answered {said}"

    def desktop(self, action: str) -> dict:
        path = f"/v1/machines/{self.machine}/desktop"
        status, said = self.ask("POST", path, {"action": action})
        assert status == 200, f"{action} answered {status}: {said}"
        return said

    def screen(self, view_only: bool) -> "Screen":
        body = {"purpose": "vnc", "viewOnly": view_only}
        status, given = self.ask("POST", f"/v1/machines/{self.machine}/access", body)
        assert status == 200, f"a vnc ticket answered {status}: {given}"
        return Screen(self, given)


class Screen:
    """One WebSocket to /vnc and the RFB on it."""

    def __init__(self, person: Person, given: dict):
        self.sock = socket.create_connection((person.host, person.port), timeout=60)
        key = base64.b64encode(os.urandom(16)).decode()
        head = (f"GET {given['url']} HTTP/1.1\r\nHost: {person.host}:{person.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                "Sec-WebSocket-Version: 13\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Protocol: hostbox-vnc.v1, "
                f"hostbox-ticket.{given['ticket']}\r\nOrigin: {person.base}\r\n"
                f"Cookie: {person.cookie}\r\n\r\n")  # fmt: skip
        self.sock.sendall(head.encode())
        self.held = b""
        while b"\r\n\r\n" not in self.held and (got := self.sock.recv(65536)):
            self.held += got
        said, _, self.held = self.held.partition(b"\r\n\r\n")
        assert said.startswith(b"HTTP/1.1 101"), said.split(b"\r\n")[0].decode()
        self.data, self.asked, self.waiting = b"", 0.0, False
        self.inflate = zlib.decompressobj()
        self.shake()

    def frame(self) -> None:
        """One WebSocket frame's payload into self.data. Nothing read is taken until
        the whole frame is there, so a timeout leaves it to read again."""
        while (whole := self.framed()) is None:
            if not (got := self.sock.recv(65536)):
                raise ConnectionError("hostboxd closed the screen's connection")
            self.held += got
        first, payload = whole
        if (kind := first & 0x0F) == 8:
            raise ConnectionError(f"hostboxd closed the screen: {payload[2:]!r}")
        self.send(payload, 0xA) if kind == 9 else None
        self.data += payload if kind in (0, 2) else b""

    def framed(self) -> tuple[int, bytes] | None:
        held, at = self.held, 2
        size = held[1] & 0x7F if len(held) >= 2 else 0
        if size >= 126:
            at = 4 if size == 126 else 10
            size = int.from_bytes(held[2:at]) if len(held) >= at else 2**63
        if len(held) < max(2, at + size):
            return None
        self.held = held[at + size :]
        return held[0], held[at : at + size]

    def take(self, n: int) -> bytes:
        while len(self.data) < n:
            self.frame()
        out, self.data = self.data[:n], self.data[n:]
        return out

    def send(self, data: bytes, opcode: int = 2) -> None:
        mask, size, first = os.urandom(4), len(data), 0x80 | opcode
        head = bytes([first, 0x80 | size]) if size < 126 else struct.pack(
            ">BBH", first, 0xFE, size)  # fmt: skip
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(head + mask + masked)

    def shake(self) -> None:
        assert self.take(12) == b"RFB 003.008\n"
        self.send(b"RFB 003.008\n")
        assert 1 in self.take(self.take(1)[0]), "the screen asks a password"
        self.send(b"\x01")
        assert self.take(4) == bytes(4)
        self.send(b"\x01")  # shared, as the relay makes it anyway
        self.width, self.height = struct.unpack(">HH", self.take(4))
        self.take(16)
        self.take(struct.unpack(">I", self.take(4))[0])
        n = len(ENCODINGS)
        self.send(struct.pack(f">BxH{n}i", 2, n, *ENCODINGS))

    def request(self, incremental: bool) -> None:
        self.send(struct.pack(">BBHHHH", 3, incremental, 0, 0, self.width, self.height))
        self.asked, self.waiting = time.monotonic(), True

    def ready(self) -> None:
        """An ask waits at the server, as the page's does once it drew the last."""
        if not self.waiting:
            time.sleep(max(0.0, self.asked + GAP - time.monotonic()))
            self.request(True)

    def update(self, deadline: float, below: int = 0) -> int:
        """Reads until an update is whole, asking as screen.js does, and says how
        many of its rectangles reach below that row; an update of none is not one."""
        while True:
            self.ready()
            self.sock.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                kind = self.take(1)[0]
            except TimeoutError:
                raise TimeoutError("no update came") from None
            finally:
                self.sock.settimeout(60)
            assert kind in (0, 2), f"the screen sent message type {kind}"
            if kind == 0 and (rects := self.rects(below)):
                return rects

    def rects(self, below: int) -> int:
        n, reach = struct.unpack(">xH", self.take(3))[0], 0
        for _ in range(n):
            _, y, w, h, encoding = struct.unpack(">HHHHi", self.take(12))
            reach += y + h > below
            if encoding == 16:
                self.inflate.decompress(self.take(struct.unpack(">I", self.take(4))[0]))
            elif encoding in (0, 1):
                self.take(w * h * 4 if encoding == 0 else 4)
            elif encoding == -223:
                self.width, self.height = w, h
        self.waiting = False
        return reach

    def first(self, seconds: float = 60) -> float:
        """When the first whole frame, asked as the page asks it, was read."""
        self.request(False)
        self.update(time.monotonic() + seconds)
        return time.monotonic()

    def key(self, sym: int) -> None:
        self.ready()
        self.send(struct.pack(">BBxxIBBxxI", 4, 1, sym, 4, 0, sym))

    def click(self, x: int, y: int) -> None:
        self.send(b"".join(struct.pack(">BBHH", 5, mask, x, y) for mask in (0, 1, 0)))

    def quiet(self, seconds: float) -> int:
        """How many updates of any change came in that long."""
        end, seen = time.monotonic() + seconds, 0
        while time.monotonic() < end:
            try:
                seen += bool(self.update(end))
            except TimeoutError:
                break
        return seen

    def close(self) -> None:
        self.sock.close()
