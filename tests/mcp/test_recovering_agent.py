import re
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from time import monotonic, sleep

import pytest
from mcp_agent import Agent
from test_exec_contract import Listening
from test_up_docker import rig

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client.client import Client
from hostbox.daemon import FAKE_TEMPLATE
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.mcp.server import Server
from hostbox.mcp.tools import TOOLS, for_scope, offered
from hostbox.runtime.fake import COUNTER, FakeRuntime
from hostbox.store.store import Store

__all__ = ["rig"]
BIG = 2**20 + 1
TEXT = ("".join(map(chr, range(97, 123))) * BIG)[:BIG]
ATTEMPTS, PAUSE_SECONDS, DEPTH = 8, 2, 3
CHOICE = re.compile(r"(\w+), or (\w+) if the machine is (\w+)")
WHEN = re.compile(r"(\w+) for an? (\w+) machine")


class Follower:
    """A scripted agent that gets past a refusal only by doing what its next says."""

    def __init__(self, agent):
        self.agent, self.seen, self.offered = agent, [], agent.tools()
        self.depth = 0
        names = "|".join(sorted((t.name for t in TOOLS), key=len, reverse=True))
        self.named = re.compile(rf"(?<!or )\b({names})\b")

    def call(self, tool, /, **arguments):
        failed, value = self.agent.call(tool, **arguments)
        return self.recover(tool, arguments, value) if failed else value

    def recover(self, tool, arguments, refusal):
        assert self.depth < DEPTH, f"recovering {tool} is refused too deep: {refusal}"
        self.depth += 1
        try:
            for _ in range(ATTEMPTS):
                self.seen.append(refusal["code"])
                outcome = self.follow(tool, arguments, refusal)
                if outcome is None:
                    return None
                failed, refusal = outcome
                if not failed:
                    return refusal
        finally:
            self.depth -= 1
        raise AssertionError(f"{tool} never recovered: {refusal}")

    def follow(self, tool, arguments, refusal):
        step, answer = self.choose(refusal["next"], arguments), None
        self.fix(step, arguments, refusal["message"])
        if step.startswith(("Wait", "Let a call")):
            sleep(refusal["retryAfterSeconds"] or PAUSE_SECONDS)
        for named in self.named.findall(step):
            assert named in self.offered, f"{step} names a tool this scope lacks"
            if named == tool and f"{tool} again" in step:
                return self.agent.call(tool, **arguments)
            if named != tool:
                for given in self.inputs(named, refusal, arguments):
                    if (answer := self.call(named, **given)) is None:
                        return None
                self.learn(named, answer, arguments)
        return None if answer is None else (False, answer)

    def choose(self, step, arguments):
        """Keep, of each tool the step names for a state, only those for this one."""
        if not CHOICE.search(step) and not WHEN.search(step):
            return step
        given = {k: v for k, v in arguments.items() if k == "machine"}
        found = self.call("get_machine", **given)
        assert found is not None, f"no state to choose by in {step}"
        state = found["state"]
        step = CHOICE.sub(lambda m: m[2] if m[3] == state else m[1], step)
        return WHEN.sub(lambda m: m[1] if m[2] == state else "", step)

    def fix(self, step, arguments, message):
        if "Fix the argument the message names" in step:
            for name in [n for n in arguments if n in message]:
                closest = re.search(r"closest known argument: \['(\w+)'\]", message)
                value = arguments.pop(name)
                if closest:
                    arguments[closest.group(1)] = value
        if found := re.search(r"with (\w+) set to true", step):
            arguments[found.group(1)] = True
        if "confirm equal to the id or the name" in step:
            arguments["confirm"] = arguments.get("machine", arguments.get("snapshot"))
        if "Pick another name" in step:
            arguments["name"] += "-2"
        if "without failFast" in step:
            arguments.pop("failFast")

    def inputs(self, named, refusal, arguments):
        if named == "get_operation":
            return [{"operation": refusal["operationId"], "wait_seconds": 30}]
        if named == "delete_machine":
            return [{"machine": self.finished, "confirm": self.finished}]
        if named == "exec" and refusal["code"] == "no_space":
            return [{"machine": arguments["machine"], "cmd": f"rm {self.scratch}"}]
        if named == "exec":
            content, path = arguments["content"], arguments["path"]
            return [
                {"machine": arguments["machine"], "stdin": content[at : at + 2**20],
                 "cmd": f"cat {'>>' if at else '>'} {path}"}
                for at in range(0, len(content), 2**20)
            ]  # fmt: skip
        given = {"machine": arguments.get("machine"), "path": arguments.get("path")}
        properties = self.offered[named]["inputSchema"]["properties"]
        return [{k: v for k, v in given.items() if k in properties and v is not None}]

    def learn(self, named, answer, arguments):
        if named == "get_host":
            arguments["vcpus"] = answer["limits"]["maxMachineVcpus"]
        if named == "list_machines":
            arguments["machine"] = answer["machines"][0]["name"]
        if named == "list_files":
            files = [e for e in answer["guestOutput"]["entries"] if e["type"] == "file"]
            arguments["path"] = files[0]["path"]


class Scripted:
    """An agent whose answers are written in advance, tool by tool."""

    def __init__(self, answers):
        self.answers = answers

    def tools(self):
        schema = {"inputSchema": {"properties": {"machine": {}}}}
        return {name: schema for name in self.answers}

    def call(self, tool, /, **arguments):
        return self.answers[tool].pop(0)


def test_a_state_lookup_that_is_refused_is_recovered_by_following_next():
    unavailable = {
        "code": "host_unavailable",
        "message": "hostboxd is restarting",
        "next": "Wait, then call get_machine again.",
        "retryAfterSeconds": 0.01,
    }
    lookups = [(True, unavailable), (False, {"state": "suspended"})]
    agent = Scripted({"get_machine": lookups})
    step = "start_machine, or resume_machine if the machine is suspended"
    follower = Follower(agent)
    assert follower.choose(step, {"machine": "m"}) == "resume_machine"
    assert follower.seen == ["host_unavailable"]


class Local(Agent):
    """An Agent whose calls go through hostbox mcp's Server in this process."""

    def __init__(self, url, tools, token="hbo_t"):
        self.server = Server(Client(url, token), tools, None)

    def ask(self, method, **params):
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        return self.server.handle(message)


@pytest.fixture
def limited(tmp_path):
    store = Store(tmp_path / "db")
    runtime = FakeRuntime(
        Capabilities(True, False, False, False, 0), store.meta.install_id,
        templates=(FAKE_TEMPLATE,),
    )  # fmt: skip
    budget = Budget(max_instances=1, mem_budget_mib=4096, vcpu_budget=4)
    host = Host(budget=budget, max_queue=1)
    server = Listening(partial(create_app, store, runtime, host, "hbo_t"))
    yield server, server.app
    server.stop()
    store.close()


@pytest.fixture(params=["fake", pytest.param("docker", marks=pytest.mark.docker)])
def follower(request):
    started = request.getfixturevalue("hostbox" if request.param == "fake" else "rig")
    agent = Agent(started.env())
    follower = Follower(agent)
    follower.env = started.env()
    yield follower
    for machine in agent.tool("list_machines")["machines"]:
        agent.call("delete_machine", machine=machine["id"], confirm=machine["id"])
    agent.close()


def test_a_scripted_agent_recovers_from_each_refusal_by_following_next(follower):
    made = follower.call("create_machine", name="w", memMib=512, desiredState="stopped")
    assert made["spec"]["memMiB"] == 512
    again = follower.call("create_machine", name="w", desiredState="stopped")
    assert again["name"] == "w-2"
    sized = follower.call("create_machine", name="s", vcpus=99, desiredState="stopped")
    assert sized["state"] == "stopped"
    assert follower.call("create_machine", name="b", memMiB=1, desiredState="stopped")
    assert follower.call("get_machine", machine="nope")["name"]
    wrote = follower.call("exec", machine="w", cmd="echo hi > /data/home/note")
    assert wrote["exitCode"] == 0
    deep = follower.call("write_file", machine="w", path="/data/home/a/b", content="x")
    assert deep["size"] == 1
    read = follower.call("read_file", machine="w", path="/data/home")
    assert read["guestOutput"]["content"] in ("hi\n", "x")
    big = {"path": "/data/home/big", "content": TEXT}
    assert follower.call("write_file", machine="w", **big)["exitCode"] == 0
    listed = follower.call("list_files", machine="w")["guestOutput"]["entries"]
    assert {e["path"]: e["size"] for e in listed}["/data/home/big"] == BIG
    read = follower.call("read_file", machine="w", path=big["path"], max_bytes=2**20)
    assert read["guestOutput"]["content"] == TEXT[: 2**20]
    assert follower.call("save_snapshot", machine="w", name="keep")["name"] == "keep"
    gone = follower.call("delete_machine", machine="w-2", confirm="wrong")
    assert gone == {"deleted": True}
    assert follower.seen == [
        "unknown_field", "name_taken", "spec_not_allowed", "bad_request", "not_found",
        "missing_parent", "not_a_file", "too_large",
        "machine_not_stopped", "delete_confirmation_required",
    ]  # fmt: skip


def test_a_scripted_agent_waits_its_turn_by_following_next(follower):
    agent = follower.agent
    for index in range(agent.tool("get_host")["pool"]["maxInstances"]):
        agent.tool("create_machine", name=f"p{index}")
    queued = follower.call("create_machine", name="q", failFast=True, wait_seconds=0)
    assert queued["state"] == "queued"
    assert agent.tool("create_machine", name="r", wait_seconds=0)["state"] == "queued"
    refusal = agent.refusal("stop_machine", machine="q")
    pinned = Follower(Agent(follower.env, "--machine", "r"))
    held = pinned.agent.refusal("stop_machine")
    for name in ("p0", "p1"):
        assert agent.tool("delete_machine", machine=name, confirm=name)["deleted"]
    stopped = follower.recover("stop_machine", {"machine": "q"}, refusal)
    assert stopped["state"] == "stopped"
    assert pinned.recover("stop_machine", {}, held)["state"] == "stopped"
    assert pinned.seen[0] == "operation_conflict" and pinned.agent.close() == 0
    assert follower.call("start_machine", machine="q")["state"] == "running"
    failed, suspended = agent.call("suspend_machine", machine="q")
    if failed:
        assert follower.recover("suspend_machine", {"machine": "q"}, suspended)
    else:
        assert follower.call("stop_machine", machine="q")["state"] == "stopped"
    assert agent.tool("get_machine", machine="q")["state"] == "stopped"
    last = "operation_conflict" if not failed else "unsupported_on_runtime"
    assert follower.seen[0] == "no_capacity" and follower.seen[-1] == last
    assert "operation_conflict" in follower.seen[1:-1]


def test_a_scripted_agent_gets_past_each_limit_by_following_next(limited):
    server, app = limited
    admin = Local(server.url, offered(admin=True))
    follower = Follower(Local(server.url, offered()))
    hostname = admin.tool("get_host")["hostname"]
    admin.tool("drain_host", confirm=hostname)
    sized = {"name": "a", "persistentDiskGiB": 1}
    refusal = follower.agent.refusal("create_machine", **sized)
    admin.tool("drain_host", resume=True)
    assert follower.recover("create_machine", sized, refusal)["state"] == "running"
    secret = {"name": "s", "secrets": ["k"], "desiredState": "stopped"}
    assert follower.call("create_machine", **secret)["state"] == "stopped"
    labelled = {"machine": "s", "egress": {"mode": "allowlist"}, "secrets": ["k"]}
    labelled["metadata"] = {"k": "v"}
    assert follower.call("update_machine", **labelled)["metadata"] == {"k": "v"}
    follower.scratch = "/data/home/fill"
    follower.call("exec", machine="a", cmd=f"fallocate -l 1024M {follower.scratch}")
    note = {"machine": "a", "path": "/data/home/n", "content": "x"}
    assert follower.call("write_file", **note)["size"] == 1
    with ThreadPoolExecutor(8) as pool:
        for _ in range(8):
            held = {"machine": "a", "cmd": COUNTER, "timeout_seconds": 1}
            pool.submit(follower.agent.call, "exec", **held)
        deadline = monotonic() + 10
        while app.state.seats.taken.total() < 8:
            assert monotonic() < deadline
            sleep(0.01)
        assert follower.call("exec", machine="a", cmd="true")["exitCode"] == 0
    queued = {"name": "q", "wait_seconds": 0}
    assert follower.call("create_machine", **queued)["state"] == "queued"
    refusal = follower.agent.refusal("create_machine", **queued | {"name": "r"})
    assert follower.agent.tool("delete_machine", machine="q", confirm="q")["deleted"]
    queued["name"] = "r"
    assert follower.recover("create_machine", queued, refusal)["state"] == "queued"
    assert follower.seen == [
        "host_unavailable", "bad_request", "feature_disabled", "no_space",
        "concurrency_limit", "quota_exceeded",
    ]  # fmt: skip
    body = {"name": "own", "scope": "own", "maxMachines": 1}
    token = Client(server.url, "hbo_t").create_token(body)["token"]
    own = Follower(Local(server.url, for_scope("own", None), token))
    own.finished = own.call("create_machine", name="o1", desiredState="stopped")["name"]
    assert own.call("create_machine", name="o2", desiredState="stopped")["name"] == "o2"
    assert own.seen == ["quota_exceeded"]


def test_a_scripted_agent_wakes_a_suspended_machine_by_following_next(hostbox):
    follower = Follower(agent := Agent(hostbox.env()))
    agent.tool("create_machine", name="z")
    agent.tool("suspend_machine", machine="z")
    assert follower.call("exec", machine="z", cmd="true")["exitCode"] == 0
    agent.tool("suspend_machine", machine="z")
    held = follower.call("hold_lease", machine="z", lease="work")
    assert held["leaseId"] == "work"
    assert agent.tool("get_machine", machine="z")["state"] == "running"
    agent.tool("suspend_machine", machine="z")
    assert follower.call("save_snapshot", machine="z", name="kept")["name"] == "kept"
    assert agent.tool("get_machine", machine="z")["state"] == "stopped"
    assert follower.seen == [
        "machine_not_running", "machine_not_stopped", "operation_conflict",
    ]  # fmt: skip
    assert agent.close() == 0
