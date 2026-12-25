import asyncio
import json
import threading
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from functools import partial
from time import monotonic, sleep
from unittest.mock import ANY

import pytest
from test_exec_contract import Listening
from test_recovering_agent import Local
from test_remote import call, mint, owner, remote

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli import jobs as cli_jobs
from hostbox.client import jobs, wake
from hostbox.client.client import Client, HostboxError
from hostbox.daemon import FAKE_DESKTOP, FAKE_TEMPLATE
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.mcp.tools import offered
from hostbox.runtime.fake import COUNTER, FakeRuntime
from hostbox.store.store import Store

NOTE = {"path": "/data/home/note"}
ON_D = {"machine": "d"}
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
        templates=(FAKE_TEMPLATE, FAKE_DESKTOP),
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
    agent.hold, agent.url, agent.runtime = hold, server.url, runtime
    agent.converger = server.app.state.converger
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


def test_jobs_wait_reports_lost_memory_once_before_the_lost_job(full, capsys):
    job = suspended_with_a_job(full)
    client = Client(full.url, "hbo_t")
    # A failed resume must be later than readyAt, which has whole-second precision.
    full.converger._now = lambda: datetime.now(UTC) + timedelta(seconds=2)
    full.runtime._host.images.clear()
    with pytest.raises(HostboxError, match="resume_failed"):
        client.settle(client.act("t", "resume"))
    args = Namespace(machine="t", job=job, timeout=10, json=True)
    assert cli_jobs.wait(client, args) == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": job, "status": "lost"}
    warning, lost = output.err.splitlines()
    assert "t could not resume its saved memory" in warning
    assert f"job {job} is lost" in lost


def test_jobs_wait_exits_timed_out_on_a_wake_that_outlasts_the_timeout(
    full, monkeypatch, capsys
):
    args = Namespace(machine="t", job=suspended_with_a_job(full), timeout=2, json=True)
    full.hold.clear()
    given = asked(monkeypatch, took=2)
    assert cli_jobs.wait(Client(full.url, "hbo_t"), args) == cli_jobs.TIMED_OUT
    assert given == {"wake": [2], "job": [2]}
    output = capsys.readouterr()
    assert output.err == ""
    said = json.loads(output.out)
    assert said["type"] == "resume" and said["state"] in ("queued", "running"), said
    full.hold.set()


def test_a_full_pool_answers_quota_exceeded_with_next(full):
    full.tool("create_machine", name="a")
    full.tool("create_machine", name="s", desiredState="stopped")
    refusal = full.refusal("exec", machine="s", cmd="true")
    assert (refusal["code"], refusal["retryable"]) == ("quota_exceeded", True)
    assert refusal["next"] == "Wait, then call exec again."
    assert full.tool("get_machine", machine="s")["state"] == "stopped"


def test_a_tool_says_it_woke_the_machine_and_how_long_it_waited(agent):
    agent.tool("create_machine", name="t", desiredState="stopped")
    started = agent.tool("exec", machine="t", cmd="echo hi")
    assert started["guestOutput"]["stdout"] == "hi\n"
    woke = started["woke"]
    assert (woke["type"], woke["operationId"][:3]) == ("start", "op_"), woke
    assert isinstance(woke["waitedMs"], int) and 0 <= woke["waitedMs"] < 120_000
    assert "woke" not in agent.tool("exec", machine="t", cmd="true")
    agent.tool("suspend_machine", machine="t")
    assert agent.tool("list_files", machine="t")["woke"]["type"] == "resume"


def test_desktop_tools_resume_a_machine_with_its_screen(agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d", width=1024, height=768)
    agent.tool("suspend_machine", machine="d")
    seen = agent.ask("tools/call", name="desktop_screenshot", arguments=ON_D)
    image, said = seen["result"]["content"]
    assert image["type"] == "image"
    assert json.loads(said["text"])["woke"]["type"] == "resume"
    agent.tool("suspend_machine", machine="d")
    pressed = agent.tool("desktop_action", machine="d", type="key", keys=["a"])
    assert pressed["ok"] is True and pressed["woke"]["type"] == "resume"


def test_desktop_start_starts_a_stopped_machine_and_status_does_not(agent):
    agent.tool("create_machine", name="d", templateId="desktop", desiredState="stopped")
    assert agent.refusal("desktop_status", machine="d")["code"] == "machine_not_running"
    on = agent.tool("desktop_start", machine="d")
    assert on["running"] is True and on["woke"]["type"] == "start"
    agent.tool("stop_machine", machine="d")
    blind = agent.refusal("desktop_action", machine="d", type="key", keys=["a"])
    assert blind["code"] == "desktop_not_running" and blind["woke"]["type"] == "start"
    assert "desktop_start" in blind["next"]


ON_SCREEN = {
    "browser_snapshot": {},
    "browser_click": {"ref": "e3"},
    "browser_type": {"ref": "e1", "text": "me@example.test"},
    "browser_press": {"key": "Tab"},
    "browser_navigate": {"url": "https://example.test/"},
    "browser_tab": {"tab": "t1", "action": "select"},
}


@pytest.mark.parametrize("tool", [*ON_SCREEN, "desktop_view"])
def test_a_screen_tool_resumes_a_machine_with_its_screen(agent, tool):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    agent.tool("suspend_machine", machine="d")
    said = agent.tool(tool, machine="d", **ON_SCREEN.get(tool, {}))
    assert said["woke"]["type"] == "resume" and "next" not in said, said
    assert agent.tool("get_machine", machine="d")["state"] == "running"


@pytest.mark.parametrize("tool", ON_SCREEN)
def test_a_browser_tool_on_a_started_machine_says_to_start_the_screen(agent, tool):
    agent.tool("create_machine", name="d", templateId="desktop", desiredState="stopped")
    blind = agent.refusal(tool, machine="d", **ON_SCREEN[tool])
    assert (blind["code"], blind["woke"]["type"]) == ("desktop_not_running", "start")
    assert blind["next"] == f"Call desktop_start, then call {tool} again."
    agent.tool("desktop_start", machine="d")
    assert "woke" not in agent.tool(tool, machine="d", **ON_SCREEN[tool])


def test_desktop_view_starts_a_stopped_machine_whose_link_needs_its_screen(agent):
    agent.tool("create_machine", name="d", templateId="desktop", desiredState="stopped")
    link = agent.tool("desktop_view", machine="d")
    assert "/m/" in link["url"] and link["woke"]["type"] == "start"
    assert link["next"] == "Call desktop_start: a start brings back no screen."


def until(seen, seconds=10):
    ends = monotonic() + seconds
    while not seen():
        assert monotonic() < ends, "never seen"
        sleep(0.01)


def starts(full) -> list:
    ops = Client(full.url, "hbo_t").operations()
    return [op for op in ops if op["type"] in ("start", "resume")]


def test_two_calls_at_once_wake_the_machine_once(full, monkeypatch):
    full.tool("create_machine", name="t", desiredState="stopped")
    full.hold.clear()
    settle, settling, answers = Client.settle, [], []

    def counted(self, answer, seconds=None):
        settling.append(answer.get("id"))
        return settle(self, answer, seconds)

    def call():
        caller = Local(full.url, offered())
        answers.append(caller.tool("exec", machine="t", cmd="echo hi"))

    monkeypatch.setattr(Client, "settle", counted)
    calls = [threading.Thread(target=call) for _ in range(2)]
    calls[0].start()
    until(lambda: settling)
    calls[1].start()
    until(lambda: len(settling) == 2 or not calls[1].is_alive())
    full.hold.set()
    for each in calls:
        each.join(10)
    assert [said["guestOutput"]["stdout"] for said in answers] == ["hi\n"] * 2
    woke = {said["woke"]["operationId"] for said in answers}
    assert woke == {op["id"] for op in starts(full)} and len(woke) == 1


def test_a_machine_being_deleted_is_not_woken(full, monkeypatch):
    full.tool("create_machine", name="t", desiredState="stopped")
    gone, removing = full.runtime.remove_disk, threading.Event()

    async def held(machine_id):
        await asyncio.to_thread(removing.wait)
        await gone(machine_id)

    full.runtime.remove_disk = held
    boss = Client(full.url, "hbo_t")
    boss.delete("t", confirm="t")
    try:
        assert boss.machine("t")["state"] == "deleting"
        refused = full.refusal("exec", machine="t", cmd="true")
        assert refused["code"] == "machine_not_running"
        stale = boss.machine("t") | {"state": "stopped", "operationId": None}
        monkeypatch.setattr(Client, "machine", lambda self, machine: stale)
        assert full.refusal("exec", machine="t", cmd="true") == refused | {
            "requestId": ANY}
        assert starts(full) == []
    finally:
        removing.set()


@pytest.mark.parametrize("ended", [False, True])
def test_a_machine_token_joins_a_wake_another_caller_began(full, monkeypatch, ended):
    """ended: the wake is over by the joining caller's second read of the machine."""
    made = full.tool("create_machine", name="t", desiredState="stopped")
    boss = Client(full.url, "hbo_t")
    body = {"name": "one", "scope": "machine", "machineId": made["id"]}
    token = boss.request("POST", "/v1/admin/tokens", body=body)["token"]
    full.hold.clear()
    boss.act("t", "start")
    read, answers = Client.machine, []

    def reading(self, machine):
        reads.append(machine)
        if ended and len(reads) == 2:
            full.hold.set()
            until(lambda: read(boss, machine)["state"] == "running")
        return read(self, machine)

    reads = []
    monkeypatch.setattr(Client, "machine", reading)
    caller = Local(full.url, offered(), token)
    joined = threading.Thread(
        target=lambda: answers.append(caller.ask(
            "tools/call", name="exec", arguments={"machine": "t", "cmd": "echo hi"}
        )["result"])
    )  # fmt: skip
    joined.start()
    until(lambda: len(reads) > 1 or not joined.is_alive())
    full.hold.set()
    joined.join(10)
    said = json.loads(answers[0]["content"][0]["text"])
    assert not answers[0]["isError"], said
    assert said["guestOutput"]["stdout"] == "hi\n"
    assert said["woke"]["type"] == "start" and "operationId" not in said["woke"]
    assert len(starts(full)) == 1


def test_a_rename_during_the_call_does_not_move_the_wake(full, monkeypatch):
    first = full.tool("create_machine", name="d", templateId="desktop",
                      desiredState="stopped")  # fmt: skip
    other = full.tool("create_machine", name="e", templateId="desktop",
                      desiredState="stopped")  # fmt: skip
    boss, read = Client(full.url, "hbo_t"), Client.machine

    def renaming(self, machine):
        found = read(self, machine)
        if machine == "d":
            monkeypatch.setattr(Client, "machine", read)
            boss.update(first["id"], {"name": "old"})
            boss.update(other["id"], {"name": "d"})
        return found

    monkeypatch.setattr(Client, "machine", renaming)
    on = full.tool("desktop_start", machine="d")
    assert on["running"] is True and on["woke"]["type"] == "start"
    woke = boss.request("GET", f"/v1/operations/{on['woke']['operationId']}")
    assert woke["machineId"] == first["id"]
    assert boss.machine(first["id"])["state"] == "running"
    assert boss.machine(other["id"])["state"] == "stopped"
