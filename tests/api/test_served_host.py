import re

import pytest
from starlette.testclient import TestClient, WebSocketDenialResponse

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.runtime.fake import FakeRuntime

SOCKET = "/v1/machines/m/ports/8000"


def made(store, port, allowed=()):
    runtime = FakeRuntime(Capabilities(True, False, False, False, 0), "i")
    host = Host(
        budget=Budget(max_instances=1, mem_budget_mib=1024, vcpu_budget=1),
        allowed_hosts=allowed,
    )
    return TestClient(create_app(store, runtime, host, "hbo_t", port=port))


def http(client, host, origin=None):
    headers = {"Host": host} | ({"Origin": origin} if origin else {})
    return client.get("/healthz", headers=headers).status_code


def socket(client, host):
    """403 is the Host check. 400 is past it: no ticket was offered."""
    with pytest.raises(WebSocketDenialResponse) as denied:
        client.websocket_connect(SOCKET, headers={"Host": host}).__enter__()
    return denied.value.status_code


ON_80 = ("127.0.0.1", "localhost", "127.0.0.1:80", "localhost:80")


def test_on_port_80_the_bare_and_the_80_names_are_the_same_host(store):
    client = made(store, 80)
    assert http(TestClient(client.app, base_url="http://127.0.0.1"), "127.0.0.1") == 200
    for host in ON_80:
        assert (http(client, host), socket(client, host)) == (200, 400)
        bare = host.removesuffix(":80")
        assert http(client, host, f"http://{bare}") == 200
        assert http(client, host, f"http://{bare}:80") == 403
        assert http(client, host, f"https://{bare}") == 403
    for host in ("127.0.0.1:8817", "localhost:443"):
        assert (http(client, host), socket(client, host)) == (403, 403)


def test_on_another_port_only_the_names_with_that_port_pass(store):
    client = made(store, 51234)
    for host in ("127.0.0.1:51234", "localhost:51234"):
        assert (http(client, host), socket(client, host)) == (200, 400)
        assert http(client, host, f"http://{host}") == 200
    for host in (*ON_80, "127.0.0.1:8817", "localhost:51235"):
        assert (http(client, host), socket(client, host)) == (403, 403)


LOOPBACK_ELSEWHERE = (
    "localhost:8817", "127.0.0.1:8817", "127.0.0.2:51234", "[::1]:8817",
    "[::1]", "::1", "localhost", "a.localhost:8817", "0.0.0.0:8817",
)  # fmt: skip


@pytest.mark.parametrize("entry", LOOPBACK_ELSEWHERE)
def test_a_configured_loopback_name_on_another_port_stops_the_app(store, entry):
    with pytest.raises(ValueError, match=re.escape(f"allowed_hosts entry {entry!r}")):
        made(store, 51234, (entry,))


def test_a_configured_name_that_is_not_loopback_still_passes(store):
    client = made(store, 51234, ("box.tail.ts.net", "localhost:51234"))
    for host in ("box.tail.ts.net", "localhost:51234"):
        assert (http(client, host), socket(client, host)) == (200, 400)
    assert http(client, "box.tail.ts.net", "https://box.tail.ts.net") == 200
