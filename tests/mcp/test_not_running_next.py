import asyncio
import threading
from functools import partial

import pytest
from test_exec_contract import Listening
from test_recovering_agent import Local

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client.client import made_here
from hostbox.daemon import FAKE_TEMPLATE
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.mcp.tools import next_step, offered
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

NOTE = {"path": "/data/home/note"}
REFUSING = {
    "exec": {"cmd": "true"}, "start_job": {"cmd": "true"}, "list_jobs": {},
    "list_files": {}, "read_file": NOTE, "write_file": NOTE | {"content": "x"},
    "desktop_status": {},
}  # fmt: skip
WAKES = ("start_machine", "resume_machine")


@pytest.fixture
def slow(tmp_path):
    """Machines that come up, and disks that go, only while hold is set."""
    store = Store(tmp_path / "db")
    runtime = FakeRuntime(
        Capabilities(True, True, False, False, 0), store.meta.install_id,
        templates=(FAKE_TEMPLATE,),
    )  # fmt: skip
    host = Host(budget=Budget(max_instances=4, mem_budget_mib=4096, vcpu_budget=8))
    server = Listening(partial(create_app, store, runtime, host, "hbo_t"))
    hold = threading.Event()
    hold.set()

    def held(quick):
        async def call(*args):
            await asyncio.to_thread(hold.wait)
            return await quick(*args)

        return call

    runtime.ensure_instance = held(runtime.ensure_instance)
    runtime.remove_disk = held(runtime.remove_disk)
    agent = Local(server.url, offered())
    agent.hold = hold
    yield agent
    hold.set()
    server.stop()
    store.close()


def refused(agent, tool, state):
    said = agent.refusal(tool, machine="t", **REFUSING[tool])
    assert said["code"] == "machine_not_running", said
    assert said["message"].startswith(f"machine is {state}"), said
    assert ("start it" in said["message"]) == (state == "stopped"), said
    return said["next"]


@pytest.mark.parametrize("tool", REFUSING)
def test_a_deleted_machine_is_not_started_again(slow, tool):
    slow.tool("create_machine", name="t")
    slow.tool("delete_machine", machine="t", confirm="t")
    step = refused(slow, tool, "deleted")
    assert "create_machine" in step and not any(w in step for w in WAKES), step


def test_a_machine_being_deleted_is_not_started_again(slow):
    slow.tool("create_machine", name="t")
    slow.hold.clear()
    slow.tool("delete_machine", machine="t", confirm="t", wait_seconds=0)
    step = refused(slow, "exec", "deleting")
    assert "create_machine" in step and not any(w in step for w in WAKES), step


@pytest.mark.parametrize("wake", WAKES)
def test_a_machine_coming_up_is_waited_for(slow, wake):
    slow.tool("create_machine", name="t", desiredState="stopped")
    if wake == "resume_machine":
        slow.tool("start_machine", machine="t")
        slow.tool("suspend_machine", machine="t")
    slow.hold.clear()
    slow.tool(wake, machine="t", wait_seconds=0)
    state = "starting" if wake == "start_machine" else "resuming"
    step = refused(slow, "desktop_status", state)
    assert "get_operation" in step and "desktop_status again" in step, step
    assert not any(w in step for w in WAKES), step


@pytest.mark.parametrize("state", ["stopped", "suspended"])
def test_a_resting_machine_is_woken_by_its_own_tool(slow, state):
    slow.tool("create_machine", name="t")
    slow.tool("stop_machine" if state == "stopped" else "suspend_machine", machine="t")
    step = refused(slow, "desktop_status", state)
    wake, other = WAKES if state == "stopped" else WAKES[::-1]
    assert wake in step and other not in step, step


def test_a_machine_token_is_told_to_tell_the_person_its_machine_is_gone():
    refusal = made_here("machine_not_running", "machine is deleted; said", False)
    step = next_step("exec", refusal, offered("m"))
    assert "person" in step and "create_machine" not in step, step
