"""Check outbound destinations and inject secrets at the proxy."""

import asyncio
import ipaddress
import itertools
import re
import socket
import ssl
import time
from collections import Counter, deque
from contextlib import closing, suppress
from typing import NamedTuple
from urllib.parse import urlsplit

from .authority import server_context

TIMEOUT = 10
HELLO = 65536
OK = b"HTTP/1.1 200 Connection established\r\n\r\n"
NO = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
CHUNK = re.compile(rb"([0-9A-Fa-f]{1,8})(?:;[^\r\n]*)?\r\n")
LEAF_SECONDS = 86400
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
TARGET = re.compile(r"/[\x21-\x7e]*|https://([^/]*)(/[\x21-\x7e]*)?")
FIELD = re.compile(r"[\t\x20-\x7e\x80-\xff]*")
AUTHORITY = re.compile(r"([0-9a-z.-]+)(?::([0-9]{1,5}))?")
LOG_MOST = 100
LOGGED = re.compile(r"[0-9a-z_.-]{1,253}|\[[0-9a-f:.]{2,45}\]")


class Counted:
    """A writer that adds the size of each write to one side of a log row."""

    def __init__(self, writer, row: dict, side: str):
        self.writer, self.row, self.side = writer, row, side

    def write(self, data: bytes) -> None:
        self.row[self.side] = self.row.get(self.side, 0) + len(data)
        self.writer.write(data)

    def __getattr__(self, name: str):
        return getattr(self.writer, name)


def port_named(method: str, target: str, port: str) -> int:
    with suppress(ValueError):
        given = int(port) if method == "CONNECT" else urlsplit(target).port or 80
        return given if 0 < given < 65536 else 0
    return 0


class Secret(NamedTuple):
    placeholder: str
    hosts: frozenset[str]
    header: str
    value: str


def hostname(name: str) -> str:
    return name.strip().lower().removesuffix(".")


def literal(host: str) -> bool:
    with suppress(ValueError):
        return bool(ipaddress.ip_address(host.strip("[]").split("%")[0]))
    return False


def refused_address(ip: str) -> bool:
    address = ipaddress.ip_address(ip.split("%")[0])
    address = getattr(address, "ipv4_mapped", None) or address
    return not address.is_global or address.is_multicast


async def system_resolve(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(info[4][0]) for info in found))


async def client_hello(reader: asyncio.StreamReader) -> tuple[bytes, bytes]:
    """The raw records and the handshake message they carry, up to HELLO bytes."""
    raw = message = b""
    while len(message) < 4 or len(message) < 4 + int.from_bytes(message[1:4]):
        header = await reader.readexactly(5)
        size = int.from_bytes(header[3:5])
        if header[0] != 0x16 or len(raw) + 5 + size > HELLO:
            return raw, b""
        body = await reader.readexactly(size)
        raw, message = raw + header + body, message + body
    return raw, message


def server_name(hello: bytes) -> str:
    """The SNI host name of a ClientHello handshake message, else ""."""

    def number(at: int) -> int:
        return int.from_bytes(hello[at : at + 2])

    try:
        if hello[0] != 1:
            return ""
        at = 39 + hello[38]
        at += 2 + number(at)
        at += 1 + hello[at]
        end, at = at + 2 + number(at), at + 2
        while at + 4 <= end:
            if number(at) == 0 and hello[at + 6] == 0:
                return hello[at + 9 : at + 9 + number(at + 7)].decode("ascii")
            at += 4 + number(at + 2)
    except (IndexError, UnicodeDecodeError):
        pass
    return ""


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()


async def either(*jobs) -> None:
    """Run the jobs until the first one ends, then stop the rest."""
    tasks = [asyncio.ensure_future(job) for job in jobs]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def names(authority: str, host: str, port: int) -> bool:
    found = AUTHORITY.fullmatch(authority.lower())
    return bool(found) and hostname(found[1]) == host and (
        found[2] is None or int(found[2]) == port)  # fmt: skip


def misaimed(text: str, host: str, secrets) -> bool:
    """Whether text holds the placeholder of a secret that does not name host."""
    return any(s.placeholder in text and host not in s.hosts for s in secrets)


def rewritten(head: bytes, host: str, port: int, secrets):
    """The head with each placeholder swapped in its own header, whether one was,
    the length of the body that follows, and whether it is chunked. A head the
    proxy cannot vouch for raises ValueError, and so does one that a server
    could route anywhere but host and port: by its target or its Host."""
    text = head.decode("latin-1")
    if misaimed(text, host, secrets):
        raise ValueError("a placeholder for another host")
    request, *lines = text.removesuffix("\r\n\r\n").split("\r\n")
    method, target, version = (request.split(" ") + ["", ""])[:3]
    aimed = TARGET.fullmatch(target) if request.count(" ") == 2 else None
    if not (aimed and TOKEN.fullmatch(method) and version == "HTTP/1.1") or (
            aimed[1] is not None and not names(aimed[1], host, port)):  # fmt: skip
        raise ValueError("a request line for elsewhere")
    out, fields, swapped = [request], dict[str, list[str]](), False
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not TOKEN.fullmatch(name) or not FIELD.fullmatch(value):
            raise ValueError("a malformed header")
        for s in secrets:
            if name.lower() == s.header and s.placeholder in value:
                line, swapped = f"{name}: {s.value}", True
        fields.setdefault(name.lower(), []).append(value.strip(" \t").lower())
        out.append(line)
    if len(given := fields.get("host", [])) != 1 or not names(given[0], host, port):
        raise ValueError("a Host other than the one the tunnel is for")
    coding = fields.get("transfer-encoding", [])
    sizes = set(fields.get("content-length", []))
    size = min(sizes, default="0")
    framed = coding in ([], ["chunked"]) and not (coding and sizes) and len(sizes) < 2
    if not framed or not (size.isascii() and size.isdigit()) or "upgrade" in fields:
        raise ValueError("a body the proxy cannot frame")
    head = "\r\n".join([*out, "", ""]).encode("latin-1")
    return head, swapped, int(size), bool(coding)


async def exactly(reader, writer, size: int) -> None:
    while size:
        data = await reader.readexactly(min(size, 65536))
        writer.write(data)
        await writer.drain()
        size -= len(data)


async def chunks(reader, writer) -> None:
    while True:
        line = await reader.readuntil(b"\r\n")
        if not (found := CHUNK.fullmatch(line)):
            raise ValueError("a malformed chunk")
        writer.write(line)
        if not (size := int(found[1], 16)):
            while (line := await reader.readuntil(b"\r\n")) != b"\r\n":
                writer.write(line)
            return writer.write(line)
        await exactly(reader, writer, size)
        if await reader.readexactly(2) != b"\r\n":
            raise ValueError("a chunk longer than it said")
        writer.write(b"\r\n")


def checked_list(value) -> list:
    if not isinstance(value, list):
        raise TypeError(f"expected a list, got {type(value).__name__}")
    return value


def strings(*values) -> None:
    if not all(isinstance(value, str) for value in values):
        raise TypeError("addresses, names, hosts, and a secret's fields are strings")


def secret_entry(s: dict) -> Secret:
    if not isinstance(s, dict):
        raise TypeError(f"a secret is an object, got {type(s).__name__}")
    hosts = checked_list(s["hosts"])
    strings(s["placeholder"], s["header"], s["value"], *hosts)
    names = frozenset(map(hostname, hosts))
    return Secret(s["placeholder"], names, s["header"].lower(), s["value"])


def policy_entry(e: dict) -> tuple[str, str, str, set[str], tuple[Secret, ...]]:
    if not isinstance(e, dict):
        raise TypeError(f"a policy entry is an object, got {type(e).__name__}")
    fields, hosts = (e["local"], e["peer"], e["machine"]), checked_list(e["hosts"])
    strings(*fields, *hosts)
    secrets = tuple(map(secret_entry, checked_list(e.get("secrets", []))))
    return *fields, {hostname(h) for h in hosts}, secrets


def checked_authority(given) -> dict[str, str] | None:
    if given is not None:
        if not isinstance(given, dict):
            raise TypeError("the authority is an object with a cert and a key")
        strings(given["cert"], given["key"])
    return given


class Proxy:
    def __init__(self, port=443, resolve=system_resolve, refuses=refused_address,
                 connect=asyncio.open_connection, trust: ssl.SSLContext | None = None):
        self.port, self.resolve, self.refuses = port, resolve, refuses
        self.connect, self.trust = connect, trust or ssl.create_default_context()
        self.most, self.open_now = 256, Counter[str | tuple[str, str]]()
        self.policy: dict[tuple[str, str], tuple] = {}
        self.authority: dict[str, str] | None = None
        self.leaves: dict[tuple[str, str], tuple[float, ssl.SSLContext]] = {}
        self.tallies: Counter[tuple[str, str]] = Counter()
        self.generations = itertools.count(1)
        self.logs: dict[str, deque[dict]] = {}
        self.since: dict[str, float] = {}

    def set_policy(self, entries: list[dict], authority: dict | None = None) -> None:
        """Replace the policy and the authority whole, or raise and change nothing.
        An entry keeps its generation while it stays unchanged; one that is new,
        changed, or back after leaving gets a new one."""
        policy, authority = {}, checked_authority(authority)
        entries = map(policy_entry, checked_list(entries))
        for local, peer, machine, hosts, secrets in entries:
            pair, grant = (local, peer), (machine, hosts, secrets)
            old = self.policy.get(pair)
            same = old is not None and old[1:] == grant
            policy[pair] = old if same else (next(self.generations), *grant)
        machines = {machine for _, machine, *_ in policy.values()}
        kept = {key: n for key, n in self.tallies.items() if key[0] in machines}
        self.policy, self.tallies = policy, Counter(kept)
        self.since = {m: self.since.get(m, time.time()) for m in machines}
        self.logs = {m: rows for m, rows in self.logs.items() if m in machines}
        if authority != self.authority:
            self.authority, self.leaves = authority, {}
        named = {(machine, host) for _, machine, _, secrets in policy.values()
                 for s in secrets for host in s.hosts}  # fmt: skip
        self.leaves = {k: leaf for k, leaf in self.leaves.items() if k in named}

    def counts(self) -> list[dict]:
        keys = ("machine", "result")
        rows = sorted(self.tallies.items())
        return [dict(zip(keys, k, strict=True), count=n) for k, n in rows]

    def log(self, machine: str) -> dict:
        rows = [dict(row) for row in self.logs.get(machine, ())]
        return {"since": self.since.get(machine), "kept": LOG_MOST, "connections": rows}

    def note(self, machine: str, host: str, port: int, row: dict, current) -> None:
        """Log a connection by its host and port alone, while its entry stands."""
        if current() and LOGGED.fullmatch(host):
            row |= {"at": round(time.time(), 3), "host": host, "port": port,
                    "result": "refused", "bytesOut": 0, "bytesIn": 0}  # fmt: skip
            self.logs.setdefault(machine, deque(maxlen=LOG_MOST)).appendleft(row)

    async def handle(self, reader, writer) -> None:
        """Count each connection once, under the entry it was accepted with:
        allowed once its first byte goes upstream, else refused, and not at all
        once that entry has left or changed."""
        info = writer.get_extra_info
        pair = info("sockname")[0], info("peername")[0]
        generation, machine, hosts, secrets = self.policy.get(pair, (0, "", set(), ()))
        counted, admits, row = False, machine if generation else pair, {}

        def current() -> bool:
            return generation == self.policy.get(pair, (0,))[0] != 0

        def tally(result: str, again: bool = False) -> None:
            nonlocal counted
            if current() and (again or not counted):
                self.tallies[(machine, result)] += 1
                if "host" in row and not counted:
                    row["result"] = result
            counted = True

        if self.open_now[admits] >= self.most:
            tally("refused")
            return writer.close()
        self.open_now[admits] += 1
        try:
            async with asyncio.timeout(TIMEOUT):
                head = await reader.readuntil(b"\r\n\r\n")
            text = head.decode("latin-1")
            await self.tunnel(machine, hosts, secrets, current, tally, row, text,
                              reader, writer)  # fmt: skip
        except (OSError, ValueError, EOFError, asyncio.LimitOverrunError):
            pass
        finally:
            tally("refused")
            self.open_now[admits] -= 1
            if not self.open_now[admits]:
                del self.open_now[admits]
            writer.close()

    async def tunnel(self, machine, hosts, secrets, current, tally, row, head,
                     reader, writer):  # fmt: skip
        """The CONNECT head is the proxy's alone and goes no further: only bytes
        after it reach the host."""
        method, _, target = head.partition("\r\n")[0].partition(" ")
        target = target.partition(" ")[0]
        name, _, port = target.rpartition(":")
        plain = urlsplit(target).hostname or ""
        plain = f"[{plain}]" if ":" in plain else plain  # an IPv6 literal, as named
        host = hostname(name if method == "CONNECT" else plain)
        self.note(machine, host, port_named(method, target, port), row, current)
        if method != "CONNECT" or literal(host) or host not in hosts or not current():
            return await self.refuse(writer, tally)
        if misaimed(head, host, secrets):
            return await self.refuse(writer, tally)
        addresses = []
        with suppress(OSError):
            addresses = await self.resolve(host) if port == str(self.port) else []
        if not addresses or any(map(self.refuses, addresses)) or not current():
            return await self.refuse(writer, tally)
        opened = any(host in secret.hosts for secret in secrets)
        leaf = await self.leaf(machine, host) if opened else None
        writer.write(OK)
        if leaf:
            return await self.substitute(host, leaf, secrets, addresses, current,
                                         tally, row, reader, writer)  # fmt: skip
        async with asyncio.timeout(TIMEOUT):
            hello, message = await client_hello(reader)
        if hostname(server_name(message)) != host:
            return tally("refused")
        up_reader, up_writer = await self.open(addresses, current)
        with closing(up_writer):
            if current():
                tally("allowed")
                up = Counted(up_writer, row, "bytesOut")
                up.write(hello)
                back = Counted(writer, row, "bytesIn")
                await asyncio.gather(pipe(reader, up), pipe(up_reader, back))

    async def substitute(self, host, leaf, secrets, addresses, current, tally, row,
                         reader, writer):  # fmt: skip
        """Open TLS as host, with a leaf the install's authority signs, and send
        each request on over TLS with its placeholders swapped. The connection
        counts once, by its first request, and again for a refused one."""
        async with asyncio.timeout(TIMEOUT):
            await writer.start_tls(leaf)
        back, up = await self.open(addresses, current)
        with closing(up):
            async with asyncio.timeout(TIMEOUT):
                await up.start_tls(self.trust, server_hostname=host)
            sent = self.requests(host, secrets, current, tally, row, reader, writer,
                                 up)  # fmt: skip
            await either(sent, pipe(back, Counted(writer, row, "bytesIn")))

    async def requests(self, host, secrets, current, tally, row, reader, writer, up):
        body = Counted(up, row, "bytesOut")
        while head := await reader.readuntil(b"\r\n\r\n"):
            row["bytesOut"] = row.get("bytesOut", 0) + len(head)  # before a swap
            try:
                head, swapped, size, chunked = rewritten(head, host, self.port,
                                                         secrets)  # fmt: skip
            except ValueError:
                tally("refused", again=True)
                return writer.write(NO)
            if not current():
                return
            tally("substituted" if swapped else "allowed")
            up.write(head)
            await (chunks(reader, body) if chunked else exactly(reader, body, size))
            await up.drain()

    async def leaf(self, machine: str, host: str) -> ssl.SSLContext:
        """A server context for host that refuses a hello naming anything else, one
        for each machine, so no machine's connections find another's leaf."""
        made, ca = self.leaves.get((machine, host)), self.authority
        if ca is None:
            raise ValueError("no authority to sign with")
        if made is None or made[0] < time.monotonic() - LEAF_SECONDS:
            context = await asyncio.to_thread(server_context, ca, host)
            context.sni_callback = lambda _, name, __: (
                None if hostname(name or "") == host
                else ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME)  # fmt: skip
            made = time.monotonic(), context
            if self.authority is ca:
                self.leaves[(machine, host)] = made
        return made[1]

    async def open(self, addresses: list[str], current):
        """Try each address in turn, each only while the request is current."""
        for address in addresses:
            if not current():
                break
            with suppress(OSError):
                async with asyncio.timeout(TIMEOUT):
                    return await self.connect(address, self.port)
        raise ConnectionAbortedError

    async def refuse(self, writer, tally) -> None:
        tally("refused")
        writer.write(NO)
        await writer.drain()
