import asyncio
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
from contextlib import suppress

import pytest

from hostbox.egress import control
from hostbox.egress.proxy import Proxy, refused_address

LISTED, LOOP, NO = "pypi.example", "127.0.0.1", b"HTTP/1.1 403 Forbidden"
PRIVATE = {"ten.example": "10.0.0.5", "lo.example": "127.0.0.2",
           "meta.example": "169.254.169.254", "six.example": "::1"}
ENTRY = dict(machine="m_a", local=LOOP, peer=LOOP, hosts=[LISTED, LOOP, *PRIVATE])


def hello(name: str) -> bytes:
    tls = ssl.create_default_context().wrap_bio(
        ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=name)
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return out.read()


async def told(path: str, request: bytes) -> bytes:
    return await asyncio.to_thread(control.send, path, request)


def fragment(record: bytes, at: int = 40) -> bytes:
    head, body = record[:3], record[5:]
    return b"".join(head + len(p).to_bytes(2) + p for p in (body[:at], body[at:]))


async def resolve(host):
    return [PRIVATE.get(host, LOOP)]


def run(scenario):
    """A proxy on loopback, where 127.0.0.1 stands in for a public address."""

    async def main():
        upstream, sent = [], []

        async def answer(reader, writer):
            if data := await reader.read(4096):
                upstream.append(data)
            writer.write(b"upstream says hi")
            writer.close()

        up = await asyncio.start_server(answer, LOOP, 0)
        port = up.sockets[0].getsockname()[1]
        proxy = Proxy(port, resolve, lambda ip: ip != LOOP and refused_address(ip))
        proxy.set_policy([ENTRY])
        server = await asyncio.start_server(proxy.handle, LOOP, 0)

        async def ask(head: str, sni="", wrap=bytes, at=lambda _: None):
            """Send the headers and the hello in two parts each, with at() between."""
            reader, writer = await asyncio.open_connection(*ask.where)
            writer.write(head[:20].encode())
            while not proxy.open_now:
                await asyncio.sleep(0)
            at("headers")
            writer.write(head[20:].encode())
            status = await reader.readuntil(b"\r\n\r\n")
            if b" 200 " in status:
                sent.append(wrap(hello(sni or head.split()[1].rsplit(":", 1)[0])))
                writer.write(sent[-1][:20])
                at("hello")
                writer.write(sent[-1][20:])
            body = b""
            with suppress(ConnectionResetError):
                body = await asyncio.wait_for(reader.read(), 5)
            writer.close()
            return status.split(b"\r\n")[0], body

        ask.where = server.sockets[0].getsockname()
        async with server, up:
            await scenario(proxy, ask, port, upstream, sent)

    asyncio.run(main())


def connect(host: str, port) -> str:
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n"


def counts(proxy):
    return {(c["machine"], c["result"]): c["count"] for c in proxy.counts()}


@pytest.mark.parametrize("wrap", [bytes, fragment], ids=["whole", "split hello"])
def test_a_listed_host_answers_through_the_tunnel(wrap):
    async def scenario(proxy, ask, port, upstream, sent):
        status, body = await ask(connect(LISTED, port), wrap=wrap)
        assert status == b"HTTP/1.1 200 Connection established"
        assert (body, b"".join(upstream)) == (b"upstream says hi", sent[0])
        assert counts(proxy) == {("m_a", "allowed"): 1}

    run(scenario)


PLAIN = f"GET http://{LISTED}/ HTTP/1.1\r\nHost: {LISTED}\r\n\r\n"
REFUSED = ["unlisted.example", LOOP, "[::1]", *PRIVATE, "port 22", "plain"]


@pytest.mark.parametrize("host", REFUSED)
def test_unlisted_literal_private_other_port_and_plain_http_are_refused(host):
    async def scenario(proxy, ask, port, upstream, sent):
        head = {"port 22": connect(LISTED, 22), "plain": PLAIN}
        status, _ = await ask(head.get(host, connect(host, port)))
        assert (status, upstream) == (NO, [])
        assert list(counts(proxy)) == [("m_a", "refused")]

    run(scenario)


def test_the_proxy_connects_to_the_address_it_checked():
    async def scenario(proxy, ask, port, upstream, sent):
        asked, trap, answers = [], [], iter([[LOOP], ["::1"]])
        catch = await asyncio.start_server(
            lambda _, w: trap.append(w.close()), "::1", port)

        async def rebinding(host):
            asked.append(host)
            return next(answers)

        proxy.resolve = rebinding
        async with catch:
            _, body = await ask(connect(LISTED, port))
        assert (body, trap, asked) == (b"upstream says hi", [], [LISTED])

    run(scenario)


RECORD = b"\x16\x03\x01\x40\x00" + bytes(16384)
TOO_LONG = b"\x16\x03\x01\x00\x04\x01\x02\x00\x00" + RECORD * 5
NOT_TLS = b"\x17\x03\x03\x00\x01x" + hello(LISTED)
JUNK = {"other name": hello("other.example"), "past the bound": TOO_LONG,
        "not TLS": NOT_TLS}


@pytest.mark.parametrize("junk", JUNK)
def test_a_hello_for_another_name_past_the_bound_or_not_tls_is_refused(junk):
    async def scenario(proxy, ask, port, upstream, sent):
        _, body = await ask(connect(LISTED, port), wrap=lambda _: JUNK[junk])
        assert (body, upstream, counts(proxy)) == (b"", [], {("m_a", "refused"): 1})

    run(scenario)


def test_refused_names_leave_nothing_behind_in_the_counts():
    async def scenario(proxy, ask, port, upstream, sent):
        for i in range(50):
            name = f"{i}{'x' * 60000}.example"
            status, _ = await ask(f"CONNECT {name}:{port} HTTP/1.1\r\n\r\n")
            assert status == NO
        assert counts(proxy) == {("m_a", "refused"): 50}
        proxy.set_policy([])
        assert proxy.counts() == []

    run(scenario)


def test_a_guest_holds_only_so_many_connections_at_once():
    async def scenario(proxy, ask, port, upstream, sent):
        proxy.most, where = 2, ask.where
        held = [await asyncio.open_connection(*where) for _ in range(2)]
        await asyncio.sleep(0.05)
        reader, writer = await asyncio.open_connection(*where)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        held.pop()[1].close()
        await asyncio.sleep(0.05)
        status, _ = await ask(connect(LISTED, port))
        assert status == b"HTTP/1.1 200 Connection established"
        held[0][1].close()

    run(scenario)


def test_only_global_addresses_pass():
    refused = ["10.1.2.3", "172.16.0.1", "192.168.1.1", "127.0.0.2", "169.254.169.254",
               "0.0.0.0", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1",
               "::ffff:10.0.0.1", "224.0.0.1"]
    assert all(map(refused_address, refused))
    assert not any(map(refused_address, ["1.1.1.1", "2606:4700::1111"]))


def test_policy_and_counts_travel_over_the_control_socket():
    async def scenario(proxy, ask, port, upstream, sent):
        path = f"{folder}/egress.sock"
        entry = dict(machine="m_b", local="10.0.0.2", peer="10.0.0.3", hosts=["A.org."])
        async with await asyncio.start_unix_server(control.serve(proxy), path):
            ca = {"cert": "c", "key": "k"}
            asked = json.dumps({"policy": [entry], "authority": ca}).encode()
            assert json.loads(await told(path, asked)) == {"ok": True}
            assert proxy.policy == {("10.0.0.2", "10.0.0.3"): (2, "m_b", {"a.org"}, ())}
            assert proxy.authority == ca
            proxy.tallies["m_b", "allowed"] += 1
            said = json.loads(await told(path, b'{"counts": 1}'))
        row = {"machine": "m_b", "result": "allowed", "count": 1}
        assert said == {"counts": [row]}

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        run(scenario)


EVENTS = {"gone": [[]], "back": [[], [ENTRY]], "arrives": [[ENTRY]],
          "changed": [[{**ENTRY, "hosts": [*ENTRY["hosts"], "more.example"]}]]}
STAGES = ["headers", "resolving", "resolving a private name", "name fails", "hello",
          "first address fails", "upstream"]
FIRST = "1.1.1.1"


def at_stage(proxy, stage: str, policies: list[list[dict]], stale=False):
    """Send each policy when the request reaches stage. The resolver and each
    upstream connect attempt call at() too, and record in at.effects whether
    a policy had already been sent when they ran."""
    resolve, connect = proxy.resolve, proxy.connect

    def at(now: str) -> None:
        for policy in policies if now == stage else []:
            proxy.set_policy(policy)
            at.stale = True

    async def resolving(host):
        at.effects.append(("resolve", at.stale))
        at("resolving"), at("resolving a private name"), at("name fails")
        if stage == "name fails":
            raise OSError("no")
        if stage == "first address fails":
            return [FIRST, LOOP]
        return ["10.0.0.5"] if stage.endswith("private name") else await resolve(host)

    async def connecting(address, port):
        at.effects.append((f"connect {address}", at.stale))
        if address == FIRST:
            at("first address fails")
            raise ConnectionRefusedError
        opened = await connect(address, port)
        at("upstream")
        return opened

    at.effects, at.stale = [], stale
    proxy.resolve, proxy.connect = resolving, connecting
    return at


@pytest.mark.parametrize(("stage", "event"), [
    ("before", "gone"), *((s, e) for s in STAGES for e in EVENTS)])
def test_a_request_whose_entry_leaves_or_changes_is_refused_uncounted(stage, event):
    async def scenario(proxy, ask, port, upstream, sent):
        if event == "arrives":
            proxy.set_policy([])
        at = at_stage(proxy, stage, EVENTS[event], stale=event == "arrives")
        at("before")
        _, body = await ask(connect(LISTED, port), at=at)
        assert (body, upstream, proxy.counts()) == (b"", [], [])
        assert [effect for effect, stale in at.effects if stale] == []

    run(scenario)


@pytest.mark.parametrize("stage", ["headers", "resolving", "hello",
                                   "first address fails", "upstream"])
def test_sending_the_same_policy_again_keeps_a_request_going(stage):
    async def scenario(proxy, ask, port, upstream, sent):
        at = at_stage(proxy, stage, [[dict(ENTRY)]])
        _, body = await ask(connect(LISTED, port), at=at)
        assert (body, upstream) == (b"upstream says hi", sent)
        assert counts(proxy) == {("m_a", "allowed"): 1}

    run(scenario)


async def fails(*_):
    raise OSError("no")


async def raw(ask, data: bytes, hang_up=False) -> bytes:
    """Send data and stop sending, after the proxy's answer if hang_up, and
    return what else the proxy says before it closes."""
    reader, writer = await asyncio.open_connection(*ask.where)
    writer.write(data)
    if hang_up:
        await reader.readuntil(b"\r\n\r\n")
    said = b""
    with suppress(ConnectionResetError):
        writer.write_eof()
        said = await reader.read()
    writer.close()
    return said


FAILURES = ["name fails", "no address answers", "no hello", "bad request line",
            "headers cut short", "over the cap"]


@pytest.mark.parametrize("failure", FAILURES)
def test_a_request_that_fails_on_a_standing_entry_counts_once_as_refused(failure):
    async def scenario(proxy, ask, port, upstream, sent):
        proxy.resolve = fails if failure == "name fails" else proxy.resolve
        proxy.connect = fails if failure == "no address answers" else proxy.connect
        proxy.most = 0 if failure == "over the cap" else proxy.most
        data = {"bad request line": b"NONSENSE\r\n\r\n",
                "headers cut short": b"CONNECT pypi"}
        head = data.get(failure, connect(LISTED, port).encode())
        said = await raw(ask, head, hang_up=failure == "no hello")
        assert said.startswith(NO) == (failure in ("name fails", "bad request line"))
        assert (upstream, counts(proxy)) == ([], {("m_a", "refused"): 1})

    run(scenario)


SIX = {**ENTRY, "local": "::1", "peer": "::1"}


@pytest.mark.parametrize("policy", [[SIX], [ENTRY, SIX]], ids=["moved", "two pairs"])
def test_the_connection_cap_is_per_machine_whatever_its_addresses(policy):
    async def scenario(proxy, ask, port, upstream, sent):
        proxy.most = 2
        held = [await asyncio.open_connection(*ask.where) for _ in range(2)]
        while sum(proxy.open_now.values()) < 2:
            await asyncio.sleep(0.01)
        proxy.set_policy(policy)
        async with await asyncio.start_server(proxy.handle, "::1", 0) as six:
            where = six.sockets[0].getsockname()[:2]
            reader, writer = await asyncio.open_connection(*where)
            assert await asyncio.wait_for(reader.read(), 1) == b""
            writer.close()
        assert counts(proxy) == {("m_a", "refused"): 1}
        for _, w in held:
            w.close()

    run(scenario)


CHANGED = {**ENTRY, "machine": "m_b"}
BAD = {"missing field": [CHANGED, {}],
       "hosts not a list": [CHANGED, {**SIX, "hosts": "a.org"}],
       "host not text": [CHANGED, {**SIX, "hosts": [1]}],
       "address not text": [CHANGED, {**SIX, "local": ["::1"]}],
       "entry not an object": [CHANGED, "x"], "not a list": {"local": LOOP}}


HAND_OVER = """
import io, json, socket, sys, threading
from hostbox.egress import control
listener = socket.socket(socket.AF_UNIX)
control.SOCKET = sys.argv[1]
listener.bind(control.SOCKET)
listener.listen()
def answer():
    with listener.accept()[0] as peer:
        while peer.recv(65536):
            pass
        peer.sendall(b'{"ok": true}')
threading.Thread(target=answer).start()
sys.stdin = io.StringIO("[]")
failed = control.main(["policy"])
heavy = ["asyncio", "ssl", "hostbox.egress.proxy", "hostbox.egress.authority"]
print(json.dumps([failed, [name for name in heavy if name in sys.modules]]))
"""


def test_handing_the_proxy_a_policy_loads_neither_the_proxy_nor_asyncio():
    """hostboxd hands each policy over in an exec of its own, on every machine's
    create and delete with egress, so the exec pays for each module it loads."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        argv = [sys.executable, "-c", HAND_OVER, f"{folder}/egress.sock"]
        said = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    assert said.returncode == 0, said.stderr
    assert json.loads(said.stdout.splitlines()[-1]) == [False, []]


@pytest.mark.parametrize("bad", BAD)
def test_a_rejected_policy_changes_nothing(bad):
    async def scenario(proxy, ask, port, upstream, sent):
        proxy.tallies["m_a", "allowed"] += 1
        before = dict(proxy.policy)
        path = f"{folder}/egress.sock"
        async with await asyncio.start_unix_server(control.serve(proxy), path):
            said = await told(path, json.dumps({"policy": BAD[bad]}).encode())
        assert "error" in json.loads(said)
        assert (proxy.policy, counts(proxy)) == (before, {("m_a", "allowed"): 1})
        _, body = await ask(connect(LISTED, port))
        assert body == b"upstream says hi"

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        run(scenario)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_a_handed_control_socket_serves_in_a_folder_the_proxy_cannot_read():
    async def scenario(folder):
        path = f"{folder}/egress.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            listener.listen()
            os.chmod(folder, 0)
            try:
                server = await control.answering(Proxy(), os.dup(listener.fileno()))
            finally:
                os.chmod(folder, 0o700)
            async with server:
                said = json.loads(await told(path, b'{"counts": 1}'))
        assert said == {"counts": []}

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        asyncio.run(scenario(folder))
