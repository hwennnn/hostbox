import asyncio
import ssl

import pytest
from test_lifecycle_contract import finish, serving
from test_metrics import scrape

from hostbox.store.store import Store

EGRESS = {"mode": "allowlist", "hosts": ["pypi.org"]}
TOTAL = "hostbox_egress_requests_total"


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def hello(name: str) -> bytes:
    tls = ssl.create_default_context().wrap_bio(
        ssl.MemoryBIO(), out := ssl.MemoryBIO(), server_hostname=name
    )
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    return out.read()


class Stream:
    """One side of an in-memory connection, from the fake's address pair."""

    def __init__(self, peer: str) -> None:
        self.peer, self.sent = peer, bytearray()

    def get_extra_info(self, name: str):
        return {"sockname": ("proxy", 3128), "peername": (self.peer, 1)}[name]

    def write(self, data: bytes) -> None:
        self.sent += data

    async def drain(self) -> None:
        pass

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        pass

    def close(self) -> None:
        pass


def reader(*parts: bytes) -> asyncio.StreamReader:
    given = asyncio.StreamReader()
    for part in parts:
        given.feed_data(part)
    given.feed_eof()
    return given


async def upstream(address: str, port: int):
    return reader(), Stream(address)


async def ask(proxy, machine: str, host: str) -> bytes:
    """A guest's CONNECT through the proxy, where any listed host answers."""

    async def resolve(_):
        return ["192.0.2.1"]

    proxy.resolve, proxy.refuses, proxy.connect = resolve, lambda _: False, upstream
    head = f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode()
    guest = Stream(machine)
    await proxy.handle(reader(head, hello(host)), guest)
    return bytes(guest.sent).split(b"\r\n")[0]


def counts(client) -> dict[tuple[str, str], float]:
    return {
        (dict(key[1:])["machine"], dict(key[1:])["result"]): value
        for key, value in scrape(client).items() if key[0] == TOTAL
    }  # fmt: skip


def test_allowed_and_refused_requests_show_per_machine_until_it_leaves(store):
    with serving(store) as client:
        a, b = (
            finish(client, client.post("/v1/machines", json=body))["id"]
            for body in ({"name": n, "egress": EGRESS} for n in ("a", "b"))
        )
        assert counts(client) == {}
        proxy = client.app.state.runtime.proxy
        said = [
            client.portal.call(ask, proxy, machine, host)
            for machine, host in ((a, "pypi.org"), (a, "evil.example"),
                                  (b, "evil.example"), (b, "evil.example"))
        ]  # fmt: skip
        assert said[0].endswith(b"200 Connection established")
        assert set(said[1:]) == {b"HTTP/1.1 403 Forbidden"}
        assert counts(client) == {
            (a, "allowed"): 1, (a, "refused"): 1, (b, "refused"): 2
        }  # fmt: skip
        finish(client, client.post(f"/v1/machines/{a}/stop"))
        assert counts(client) == {(b, "refused"): 2}
