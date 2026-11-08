import json

import pytest
from cli_rig import LateReaper
from mcp_agent import Agent

from hostbox.mcp import tools
from hostbox.mcp.tools import MACHINE, Tool, offered

SAMPLES = {
    "cmd": "true", "path": "/data/home/x", "content": "x", "job": "job_1",
    "lease": "work", "name": "saved",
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
