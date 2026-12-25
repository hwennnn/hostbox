"""Run in a guest from its start, for 3 s: ask the engine's resolver for an outside
name and for the gateway's and the proxy's addresses backwards, connect out, and try
the proxy. Each of the five kinds starts a probe every 10 ms on its own fixed ticks,
in a thread of its own, so a probe that waits out its timeout delays no other. Each
line is stamped as its probe ends, and ends with when the probe started."""

import os
import random
import socket
import struct
import threading
import time

proxy = os.environ.get("HTTPS_PROXY", "http://0.0.0.0:0").rsplit("/", 1)[-1]
host, port = proxy.rsplit(":", 1)
*net, last = host.split(".")
backwards = [".".join([str(int(last) + d), *net[::-1], "in-addr.arpa"])
             for d in (-1, 0)]  # fmt: skip
TICK, SECONDS = 0.01, 3


def query(name: str, kind: int) -> str:
    ask = struct.pack(">HHHHHH", random.getrandbits(16), 0x0100, 1, 0, 0, 0)
    ask += b"".join(bytes([len(p)]) + p.encode() for p in name.split(".")) + b"\0"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(0.02)
        try:
            sock.sendto(ask + struct.pack(">HH", kind, 1), ("127.0.0.11", 53))
            said = sock.recv(512)
        except OSError as error:
            return type(error).__name__
    return f"rcode={said[3] & 15} answers={struct.unpack('>H', said[6:8])[0]}"


def connect(address: tuple[str, int], ask: bytes = b"") -> str:
    with socket.socket() as sock:
        sock.settimeout(0.02)
        try:
            sock.connect(address)
            if not ask:
                return "open"
            sock.sendall(ask)
            return "said=" + sock.recv(64).decode(errors="replace").split("\r")[0]
        except OSError as error:
            return type(error).__name__


ASK = b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n"
KINDS = [("dns", "example.com", lambda: query("example.com", 1))]
KINDS += [("dns", name, lambda name=name: query(name, 12)) for name in backwards]
KINDS += [("out", "1.1.1.1:443", lambda: connect(("1.1.1.1", 443))),
          ("proxy", proxy, lambda: connect((host, int(port)), ASK))]  # fmt: skip


def probe(log, kind: str, target: str, run, began: int) -> None:
    said = run().replace(" ", "_")
    with lock:
        log.write(f"{time.time_ns()} {kind} {target} {said} {began}\n")


def ticks(log, kind: str, target: str, run, first: float) -> None:
    """Start a probe at each tick; a tick already gone when the last start returned
    is skipped, and shows as a longer interval in the log."""
    n = 0
    while (at := first + n * TICK) < first + SECONDS:
        time.sleep(max(0.0, at - time.monotonic()))
        work = (log, kind, target, run, time.time_ns())
        started.append(threading.Thread(target=probe, args=work))
        started[-1].start()
        n = int((time.monotonic() - first) / TICK) + 1


lock, started = threading.Lock(), []
with open("/run/probe.log", "a", buffering=1) as log:
    os.chmod("/run/probe.log", 0o644)
    first = time.monotonic()
    kinds = [threading.Thread(target=ticks, args=(log, *kind, first)) for kind in KINDS]
    for each in kinds:
        each.start()
    for each in kinds:
        each.join()
    for each in started:
        each.join()
    with lock:
        log.write("done\n")
