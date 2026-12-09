import asyncio
from unittest.mock import AsyncMock

from test_agent_tokens import GONE, mint, said
from test_egress_counts import EGRESS, ask

from hostbox.mcp.tools import offered


def made(client, name, egress=EGRESS):
    return client.settle(client.create({"name": name, "egress": egress}), 60)


def refused(rig, machine, host):
    said = asyncio.run(ask(rig.runtime.proxy, machine["id"], host))
    assert said == b"HTTP/1.1 403 Forbidden"


def log(client, machine):
    return client.request("GET", f"/v1/machines/{machine['id']}/egress")


def test_an_agent_reads_the_host_its_machine_was_refused_and_only_its_own(fake):
    agent = mint(fake, "agent")
    a, b = made(agent, "a", {"mode": "allowlist"}), made(fake.client, "b")
    refused(fake, a, "github.com")
    refused(fake, b, "evil.example")
    said_a = offered()["get_machine_egress"].call(agent, {"machine": "a"})
    [row] = said_a["connections"]
    assert (row["host"], row["port"], row["result"]) == ("github.com", 443, "refused")
    assert row["at"].endswith("Z") and said_a["since"] and said_a["reason"] is None
    assert [r["host"] for r in log(fake.client, b)["connections"]] == ["evil.example"]
    assert said(agent._http.get(f"/v1/machines/{b['id']}/egress")) == GONE


def test_the_log_survives_a_change_of_hosts_and_goes_with_a_stop(fake):
    a = made(fake.client, "a")
    refused(fake, a, "github.com")
    patched = {"egress": {"mode": "allowlist", "hosts": ["pypi.org", "github.com"]}}
    fake.client.settle(fake.client.update(a["id"], patched), 60)
    assert [r["host"] for r in log(fake.client, a)["connections"]] == ["github.com"]
    fake.client.settle(fake.client.act(a["id"], "stop"), 60)
    stopped = log(fake.client, a)
    assert (stopped["connections"], stopped["since"]) == ([], None)
    assert "not running" in stopped["reason"]


def test_no_network_and_an_older_proxy_say_why_there_is_no_log(fake):
    assert "none" in log(fake.client, fake.machine)["reason"]
    a = made(fake.client, "a")
    fake.runtime.egress_log = AsyncMock(return_value=None)
    said = log(fake.client, a)
    assert (said["connections"], said["since"]) == ([], None)
    assert "older" in said["reason"] and "replaces" in said["reason"]
