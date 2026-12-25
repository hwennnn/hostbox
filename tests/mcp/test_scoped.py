import json
from argparse import Namespace

import pytest
from cli_rig import LateReaper
from mcp_agent import Agent

from hostbox.client.client import Client, HostboxError
from hostbox.mcp import server, tools
from hostbox.mcp.tools import MACHINE, Tool, offered

SAMPLES = {
    "cmd": "true", "path": "/data/home/x", "content": "x", "job": "job_1",
    "lease": "work", "name": "saved", "operation": "op_none",
}  # fmt: skip
DESTRUCTIVE = {
    "deleteAfterSeconds": 60, "delete_after_seconds": 60, "deleteAt": "2026-01-01",
    "confirm": "mine", "force": True, "disks": True,
}  # fmt: skip
SOONEST_END = {"idleAction": "stop", "idleAfterSeconds": 60, "maxRunMinutes": 1}


def legal(tool):
    return {name: SAMPLES[name] for name in tool["inputSchema"]["required"]}


@pytest.fixture
def late(tmp_path):
    rig = LateReaper(tmp_path).up()
    owner = Agent(rig.env(), "--admin")
    owner.tool("create_machine", name="mine")
    pinned = Agent(rig.env(), "--machine", "mine")
    yield owner, pinned
    pinned.close()
    owner.close()
    rig.stop()


def test_no_scoped_argument_sets_a_delete_deadline(scoped):
    for tool in scoped.tools().values():
        assert "deleteAfterSeconds" not in json.dumps(tool), tool["name"]
    refusal = scoped.refusal("update_machine", deleteAfterSeconds=60)
    assert refusal["code"] == "unknown_field"
    assert scoped.tool("get_machine")["deleteAt"] is None


def test_scoped_tools_are_an_explicit_list(monkeypatch):
    new = Tool("wipe", "A new tool.", dict, {"machine": MACHINE}, ("machine",))
    monkeypatch.setattr(tools, "TOOLS", (*tools.TOOLS, new))
    assert "wipe" in offered()
    assert set(offered("mine")) == set(tools.SCOPED)
    assert "delete_machine" not in tools.SCOPED


def test_a_scoped_server_cannot_delete_its_machine(late):
    owner, pinned = late
    for name, tool in pinned.tools().items():
        for argument, value in DESTRUCTIVE.items():
            pinned.call(name, **legal(tool) | {argument: value})
    pinned.tool("update_machine", **SOONEST_END)
    for name, tool in pinned.tools().items():
        pinned.call(name, **legal(tool))

    report = owner.tool("reap_now")["reaper"]

    assert "delete" not in {action["type"] for action in report["actions"]}
    machine = owner.tool("get_machine", machine="mine")
    assert machine["state"] not in ("deleting", "deleted")
    assert machine["deleteAt"] is None


def test_a_scoped_server_cannot_name_another_machine(agent, scoped):
    other = agent.tool("get_machine", machine="other")
    listed = scoped.tools()
    for name, tool in listed.items():
        assert "machine" not in tool["inputSchema"]["properties"]
        for target in ("other", other["id"]):
            sent = legal(tool) | {"machine": target}
            assert scoped.refusal(name, **sent)["code"] == "unknown_field", name
    for walk in (f"../../{other['id']}", f"..%2F..%2F{other['id']}"):
        scoped.call("hold_lease", lease=walk)
        scoped.call("release_lease", lease=walk)
    assert agent.tool("get_machine", machine="other") == other


def test_the_scoped_update_takes_no_egress_or_secrets(scoped):
    properties = scoped.tools()["update_machine"]["inputSchema"]["properties"]
    assert not {"egress", "secrets"} & set(properties)
    for wider in (
        {"egress": {"mode": "allowlist"}},
        {"secrets": ["KEY"]},
        {"egress": None},
        {"secrets": None},
        {"deleteAfterSeconds": None},
    ):
        assert scoped.refusal("update_machine", **wider)["code"] == "unknown_field"


def test_a_scoped_server_holds_no_owner_token(scoped, hostbox):
    assert scoped.tool("get_machine")["name"] == "mine"
    rows = json.loads(hostbox("token", "ls", "--json").stdout)["tokens"]
    (traded,) = rows
    mine = json.loads(hostbox("get", "mine", "--json").stdout)
    assert (traded["scope"], traded["machineId"]) == ("machine", mine["id"])
    assert traded["lastUsedAt"] is not None
    assert hostbox("token", "revoke", traded["name"]).returncode == 0
    assert scoped.refusal("get_machine")["code"] == "invalid_key"


def test_a_scoped_server_refuses_a_token_that_reaches_more(scoped, hostbox):
    assert hostbox("connect", "local").returncode == 0
    for flags in (("--all",), ("--machine", "other")):
        made = hostbox("token", "create", f"t{len(flags)}", *flags, "--json")
        wider = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
        refused = hostbox("mcp", "--machine", "mine", **wider)
        assert refused.returncode == 3, refused.stderr
        assert "hostbox connect --machine mine" in refused.stderr
    paired = hostbox("mcp", "--host", "local", "--machine", "mine")
    assert paired.returncode == 3, paired.stderr
    assert "hostbox connect --machine mine" in paired.stderr
    pinned = hostbox("connect", "local", "--machine", "mine", "--name", "p")
    assert pinned.returncode == 0, pinned.stderr
    narrow = Agent(hostbox.env(HOSTBOX_HOST="p"), "--machine", "mine")
    assert narrow.tool("get_machine")["name"] == "mine"
    narrow.close()


def test_an_empty_machine_does_not_start_a_server(hostbox, monkeypatch):
    for name, value in hostbox.env().items():
        monkeypatch.setenv(name, value)
    client = Client.from_env()
    owner = client.token
    with pytest.raises(HostboxError) as refused:
        server.run(client, Namespace(machine="", admin=False))
    assert refused.value.code == "bad_request"
    assert client.token == owner and owner.startswith("hbo_")
    assert client.tokens() == []


def test_a_scoped_server_waits_on_its_own_operations_alone(agent, scoped):
    started = scoped.tool("stop_machine", wait_seconds=0)
    assert started["type"] == "stop" and "machineId" in started
    ended = scoped.tool("get_operation", operation=started["id"], wait_seconds=30)
    assert (ended["state"], ended["machine"]["state"]) == ("succeeded", "stopped")

    others = [
        agent.tool("stop_machine", machine="other", wait_seconds=0),
        agent.tool("start_machine", machine="mine", wait_seconds=0),
    ]
    for operation in others:
        refusal = scoped.refusal("get_operation", operation=operation["id"])
        assert refusal["code"] == "not_found", refusal
        assert "get_machine" in refusal["next"]
    assert "list_operations" not in scoped.tools()
