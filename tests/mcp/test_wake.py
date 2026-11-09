import asyncio
import json
import threading
from argparse import Namespace
from functools import partial

import pytest
from test_exec_contract import Listening
from test_recovering_agent import Local
from test_remote import call, mint, owner, remote

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli import jobs as cli_jobs
from hostbox.client import jobs, wake
from hostbox.client.client import Client, HostboxError
from hostbox.daemon import FAKE_TEMPLATE
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.mcp.tools import offered
from hostbox.runtime.fake import COUNTER, FakeRuntime
from hostbox.store.store import Store

NOTE = {"path": "/data/home/note"}
WAKING = {
    "exec": {"cmd": "echo hi"},
    "start_job": {"cmd": "true"},
    "list_jobs": {},
    "list_files": {},
    "write_file": NOTE | {"content": "x"},
}


@pytest.mark.parametrize("tool", WAKING)
def test_a_tool_wakes_a_stopped_machine(agent, tool):
    agent.tool("create_machine", name="t", desiredState="stopped")
    agent.tool(tool, machine="t", **WAKING[tool])
    assert agent.tool("get_machine", machine="t")["state"] == "running"


def test_read_file_resumes_a_suspended_machine(agent):
    agent.tool("create_machine", name="t")
    agent.tool("write_file", machine="t", content="kept", **NOTE)
    assert agent.tool("suspend_machine", machine="t")["state"] == "suspended"
    read = agent.tool("read_file", machine="t", **NOTE)
    assert read["guestOutput"]["content"] == "kept"
    assert agent.tool("get_machine", machine="t")["state"] == "running"


def test_the_exec_route_does_not_wake(agent, hostbox):
    agent.tool("create_machine", name="t", desiredState="stopped")
    with pytest.raises(HostboxError) as refused:
        Client(hostbox.url, owner(hostbox)).exec("t", {"cmd": "true"})
    assert refused.value.code == "machine_not_running"
    assert agent.tool("get_machine", machine="t")["state"] == "stopped"


def test_a_machine_token_wakes_its_own_machine(agent, hostbox):
    made = agent.tool("create_machine", name="t", desiredState="stopped")
    with remote(hostbox, mint(hostbox, "machine", made["id"])) as http:
        failed, said = call(http, "exec", cmd="echo hi")
    assert not failed, said
    assert said["guestOutput"]["stdout"] == "hi\n"
    assert agent.tool("get_machine", machine="t")["state"] == "running"


@pytest.fixture
def full(tmp_path):
    """One slot, and machines that come up only while hold is set."""
    store = Store(tmp_path / "db")
    runtime = FakeRuntime(
        Capabilities(True, True, False, False, 0), store.meta.install_id,
        templates=(FAKE_TEMPLATE,),
    )  # fmt: skip
    budget = Budget(max_instances=1, mem_budget_mib=4096, vcpu_budget=4)
    host = Host(budget=budget, max_queue=0)
    server = Listening(partial(create_app, store, runtime, host, "hbo_t"))
    quick, hold = runtime.ensure_instance, threading.Event()
    hold.set()

    async def held(spec):
        await asyncio.to_thread(hold.wait)
        return await quick(spec)

    runtime.ensure_instance = held
    agent = Local(server.url, offered())
    agent.hold, agent.url = hold, server.url
    yield agent
    hold.set()
    server.stop()
    store.close()


def test_a_wake_that_outlasts_the_wait_answers_its_operation(full):
    full.tool("create_machine", name="t", desiredState="stopped")
    full.hold.clear()
    said = full.tool("exec", machine="t", cmd="echo hi", wait_seconds=0)
    assert said["type"] == "start" and said["state"] in ("queued", "running"), said
    full.hold.set()
    picked = full.tool("get_operation", operation=said["id"], wait_seconds=10)
    assert picked["state"] == "succeeded"


def suspended_with_a_job(agent):
    agent.tool("create_machine", name="t")
    started = agent.tool("start_job", machine="t", cmd=COUNTER)
    assert agent.tool("suspend_machine", machine="t")["state"] == "suspended"
    return started["guestOutput"]["id"]


def asked(monkeypatch, took: float) -> dict:
    """The seconds each wake and each job wait is given, in order. The clock woken
    reads stands still until a wake ends, then moves on by took. A wake that took less
    than it was given is waited out; one that took all of it is looked at once."""
    given, clock = {"wake": [], "job": []}, [0.0]
    settle, wait = Client.settle, jobs.wait

    def settling(self, answer, seconds=None):
        given["wake"].append(seconds)
        clock[0] += took
        return settle(self, answer, None if took < seconds else 0)

    def waiting(client, machine, job, seconds=None):
        given["job"].append(seconds)
        return wait(client, machine, job, seconds)

    monkeypatch.setattr(wake, "monotonic", lambda: clock[0])
    monkeypatch.setattr(Client, "settle", settling)
    monkeypatch.setattr(jobs, "wait", waiting)
    return given


def test_wait_job_spends_one_wait_on_the_wake_and_the_job(full, monkeypatch):
    job = suspended_with_a_job(full)
    given = asked(monkeypatch, took=1.5)
    said = full.tool("wait_job", machine="t", job=job, wait_seconds=2)
    assert said["guestOutput"]["status"] == "running"
    assert given == {"wake": [2], "job": [2, 0.5]}


def test_wait_job_answers_a_wake_that_outlasts_the_wait_as_its_operation(
    full, monkeypatch
):
    job = suspended_with_a_job(full)
    full.hold.clear()
    given = asked(monkeypatch, took=2)
    said = full.tool("wait_job", machine="t", job=job, wait_seconds=2)
    assert said["type"] == "resume" and said["state"] in ("queued", "running"), said
    assert given == {"wake": [2], "job": [2]}
    full.hold.set()
    picked = full.tool("get_operation", operation=said["id"], wait_seconds=10)
    assert picked["state"] == "succeeded"


def test_jobs_wait_spends_its_timeout_on_the_wake_and_the_job(full, monkeypatch):
    args = Namespace(machine="t", job=suspended_with_a_job(full), timeout=2, json=False)
    given = asked(monkeypatch, took=1.5)
    assert cli_jobs.wait(Client(full.url, "hbo_t"), args) == cli_jobs.TIMED_OUT
    assert given == {"wake": [2], "job": [2, 0.5]}


def test_jobs_wait_exits_timed_out_on_a_wake_that_outlasts_the_timeout(
    full, monkeypatch, capsys
):
    args = Namespace(machine="t", job=suspended_with_a_job(full), timeout=2, json=True)
    full.hold.clear()
    given = asked(monkeypatch, took=2)
    assert cli_jobs.wait(Client(full.url, "hbo_t"), args) == cli_jobs.TIMED_OUT
    assert given == {"wake": [2], "job": [2]}
    said = json.loads(capsys.readouterr().out)
    assert said["type"] == "resume" and said["state"] in ("queued", "running"), said
    full.hold.set()


def test_a_full_pool_answers_quota_exceeded_with_next(full):
    full.tool("create_machine", name="a")
    full.tool("create_machine", name="s", desiredState="stopped")
    refusal = full.refusal("exec", machine="s", cmd="true")
    assert (refusal["code"], refusal["retryable"]) == ("quota_exceeded", True)
    assert refusal["next"] == "Wait, then call exec again."
    assert full.tool("get_machine", machine="s")["state"] == "stopped"
