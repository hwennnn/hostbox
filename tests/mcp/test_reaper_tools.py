import pytest
from cli_rig import LateReaper
from mcp_agent import Agent

from hostbox.mcp.tools import offered

IDLE_SOON = {"idleAfterSeconds": 60}
NEW_TOOLS = ("hold_lease", "release_lease", "reap_now", "drain_host")
DESCRIPTION_LIMIT = 600


@pytest.fixture
def late(tmp_path):
    rig = LateReaper(tmp_path).up()
    connected = Agent(rig.env(), "--admin")
    yield connected
    connected.close()
    rig.stop()


def settle(agent, action):
    id = action["operationId"]
    final = agent.tool("get_operation", operation=id, wait_seconds=30)
    assert final["state"] == "succeeded", final


def only_action(agent):
    report = agent.tool("reap_now")["reaper"]
    assert report["staleWrites"] == 0
    (action,) = report["actions"]
    settle(agent, action)
    return action


def test_a_lease_holds_off_reap_now_until_it_is_released(late):
    idle = late.tool("create_machine", name="idle", **IDLE_SOON)
    leased = late.tool("create_machine", name="leased", **IDLE_SOON)
    held = late.tool("hold_lease", machine="leased", lease="job", ttl_seconds=300)
    assert held["leaseId"] == "job" and held["expiresAt"]

    action = only_action(late)
    assert (action["machineId"], action["type"], action["trigger"]) == (
        idle["id"], "stop", "idle",
    )  # fmt: skip
    assert late.tool("get_machine", machine="idle")["state"] == "stopped"
    assert late.tool("get_machine", machine="leased")["state"] == "running"

    released = {"released": True}
    assert late.tool("release_lease", machine="leased", lease="job") == released
    assert late.tool("release_lease", machine="leased", lease="job") == released
    assert only_action(late)["machineId"] == leased["id"]
    assert late.tool("get_machine", machine="leased")["state"] == "stopped"
    assert late.tool("reap_now")["reaper"] == {"actions": [], "staleWrites": 0}


def test_a_lease_named_with_dots_stays_a_lease(late):
    late.tool("create_machine", name="t", **IDLE_SOON)
    for lease in ("..", ".", "a.b"):
        assert late.tool("hold_lease", machine="t", lease=lease)["leaseId"] == lease
    assert late.tool("reap_now")["reaper"]["actions"] == []
    for lease in ("..", ".", "a.b"):
        assert late.tool("release_lease", machine="t", lease=lease)["released"]
    assert only_action(late)["trigger"] == "idle"


def test_a_lease_is_refused_as_the_page_says(agent):
    agent.tool("create_machine", name="t", desiredState="stopped")
    expected = {
        "machine_not_running": ("hold_lease", {"machine": "t", "lease": "job"}),
        "not_found": ("release_lease", {"machine": "nope", "lease": "job"}),
        "bad_request": ("hold_lease", {"machine": "t", "lease": "a b"}),
    }
    for code, (tool, arguments) in expected.items():
        assert agent.refusal(tool, **arguments)["code"] == code, tool


def test_a_drain_needs_the_hostname_and_its_end_does_not(admin):
    agent = admin
    assert agent.refusal("drain_host", resume="yes")["code"] == "bad_request"
    agent.tool("create_machine", name="t")
    host = agent.tool("get_host")
    for wrong in ({}, {"confirm": "nope"}, {"confirm": "x", "resume": False}):
        refusal = agent.refusal("drain_host", **wrong)
        assert refusal["code"] == "bad_request"
        assert "get_host" in refusal["message"]
        assert host["hostname"] not in refusal["message"]
    assert agent.tool("get_host")["draining"] is False
    assert agent.tool("get_machine", machine="t")["state"] == "running"

    assert agent.tool("drain_host", confirm=host["hostname"])["draining"] is True
    (stop,) = agent.tool("list_operations", machine="t", limit=1)["operations"]
    assert (stop["type"], stop["trigger"]) == ("stop", "shutdown")
    agent.tool("get_operation", operation=stop["id"], wait_seconds=30)
    assert agent.tool("get_machine", machine="t")["state"] == "stopped"
    refusal = agent.refusal("start_machine", machine="t")
    assert (refusal["code"], refusal["retryable"]) == ("host_unavailable", True)

    assert agent.tool("drain_host", resume=True)["draining"] is False
    assert agent.tool("start_machine", machine="t")["state"] == "running"


def test_a_scoped_server_holds_leases_and_cannot_reach_the_host(agent, hostbox):
    agent.tool("create_machine", name="mine")
    scoped = Agent(hostbox.env(), "--machine", "mine")
    assert scoped.tool("hold_lease", lease="job")["leaseId"] == "job"
    assert scoped.tool("release_lease", lease="job") == {"released": True}
    for hidden in ("reap_now", "drain_host"):
        answer = scoped.ask("tools/call", name=hidden, arguments={})
        assert answer["error"]["code"] == -32602
    scoped.close()


def test_descriptions_fit_the_limit():
    tools = offered(admin=True)
    for name in NEW_TOOLS:
        assert len(tools[name].description) <= DESCRIPTION_LIMIT, name
