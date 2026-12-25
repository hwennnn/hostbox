import asyncio
from functools import partial

import httpx
from test_after_reboot import answer, made
from test_exec_contract import listening, served

from hostbox.client.client import Client

DOWN = (
    "the firewall table inet hostbox is missing, and loading "
    "/etc/hostbox/firewall.nft failed: Error: Operation not permitted"
)


class Down:
    down: str | None = DOWN

    async def run(self):
        await asyncio.Event().wait()


def served_down(store, runtime, port=8817):
    app = served(store, runtime, "sha256:b", port)
    app.state.firewall = Down()
    return app


def test_while_the_table_is_down_healthz_says_so_and_nothing_starts(store):
    runtime, machine = made(store)
    with listening(partial(served_down, store, runtime)) as server:
        client = Client(server.url, "hbo_t")
        http = client._http
        stop = answer(http, "POST", f"/v1/machines/{machine['id']}/stop")
        assert client.settle(stop.json(), 60)["state"] == "stopped"
        health = httpx.get(f"{server.url}/healthz").json()
        assert (health["status"], health["reason"]) == ("degraded", DOWN)
        start = f"/v1/machines/{machine['id']}/start"
        for path, body in ((start, {}), ("/v1/machines", {"name": "o"})):
            refused = answer(http, "POST", path, **body)
            assert refused.status_code == 503, refused.text
            error = refused.json()["error"]
            assert (error["code"], error["message"], error["retryable"]) == (
                "host_unavailable", DOWN, True,
            )  # fmt: skip
        server.app.state.firewall.down = None
        assert httpx.get(f"{server.url}/healthz").json()["status"] == "ok"
        assert "reason" not in httpx.get(f"{server.url}/healthz").json()
