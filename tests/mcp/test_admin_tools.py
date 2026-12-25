import subprocess
import sys

import pytest
from mcp_agent import Agent

ADMIN = ("drain_host", "reap_now", "delete_snapshot")
NOT_OFFERED = -32602
DEADLINE = {"deleteAfterSeconds": 3600}


@pytest.fixture
def stranger(hostbox):
    connected = Agent(hostbox.env())
    yield connected
    connected.close()


def alive(agent, name):
    return agent.tool("get_machine", machine=name)["state"] == "running"


def test_admin_tools_need_the_flag(agent, admin):
    assert not set(ADMIN) & set(agent.tools())
    assert set(ADMIN) <= set(admin.tools())
    for name in ADMIN:
        answer = agent.ask("tools/call", name=name, arguments={})
        assert answer["error"]["code"] == NOT_OFFERED


def test_admin_cannot_widen_a_scoped_server(hostbox):
    argv = [sys.executable, "-m", "hostbox", "mcp", "--machine", "m", "--admin"]
    done = subprocess.run(argv, env=hostbox.env(), capture_output=True, text=True)
    assert done.returncode != 0
    assert "not allowed with" in done.stderr


def test_a_scoped_server_lists_save_snapshot(scoped, agent):
    assert "save_snapshot" in scoped.tools()
    scoped.tool("stop_machine")
    saved = scoped.tool("save_snapshot", name="kept")
    assert saved["machineId"] == agent.tool("get_machine", machine="mine")["id"]
    assert scoped.refusal("save_snapshot", name="x", machine="other")["code"] == (
        "unknown_field"
    )


def test_a_session_deletes_what_it_made(agent):
    made = agent.tool("create_machine", name="t", wait_seconds=0)
    assert made["machineId"]
    renamed = agent.tool("update_machine", machine="t", name="u")
    agent.tool("get_operation", operation=made["id"], wait_seconds=30)
    gone = agent.tool("delete_machine", machine="u", confirm=renamed["id"])
    assert gone == {"deleted": True}


def test_a_session_cannot_delete_another_sessions_machine(agent, stranger):
    theirs = stranger.tool("create_machine", name="theirs")
    for named in ("theirs", theirs["id"]):
        refusal = agent.refusal("delete_machine", machine=named, confirm=named)
        assert refusal["code"] == "permission_denied"
    assert alive(stranger, "theirs")


def test_a_name_used_again_is_not_the_machine_this_session_made(agent, stranger):
    agent.tool("create_machine", name="t")
    agent.tool("delete_machine", machine="t", confirm="t")
    stranger.tool("create_machine", name="t")
    refusal = agent.refusal("delete_machine", machine="t", confirm="t")
    assert refusal["code"] == "permission_denied"
    assert alive(stranger, "t")


def test_a_deadline_is_no_way_around_the_delete_limit(agent, stranger):
    agent.tool("create_machine", name="mine")
    assert agent.tool("update_machine", machine="mine", **DEADLINE)["deleteAt"]
    stranger.tool("create_machine", name="theirs")
    refusal = agent.refusal("update_machine", machine="theirs", **DEADLINE)
    assert refusal["code"] == "permission_denied"
    assert agent.tool("get_machine", machine="theirs")["deleteAt"] is None
    assert agent.tool("update_machine", machine="theirs", name="renamed")


def test_admin_deletes_any_machine(admin, stranger):
    stranger.tool("create_machine", name="theirs")
    assert admin.tool("update_machine", machine="theirs", **DEADLINE)["deleteAt"]
    gone = admin.tool("delete_machine", machine="theirs", confirm="theirs")
    assert gone == {"deleted": True}
