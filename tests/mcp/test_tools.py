import json
from contextlib import closing
from datetime import UTC, datetime
from threading import Timer
from time import monotonic

import httpx
import pytest
from api_page import PAGE, row_arguments, tool_rows
from mcp_agent import Agent

from hostbox.api.watch import BATCH
from hostbox.client.client import Client, HostboxError
from hostbox.mcp.tools import offered
from hostbox.runtime.fake import COUNTER
from hostbox.store.store import Store

FIELDS = {
    "code", "message", "retryable", "retryAfterSeconds", "operationId", "requestId",
}  # fmt: skip
SCOPED = {
    "get_machine", "update_machine", "start_machine", "stop_machine",
    "suspend_machine", "resume_machine", "exec", "list_files", "read_file",
    "write_file", "hold_lease", "release_lease", "get_operation",
    "get_machine_metrics", "get_machine_egress", "save_snapshot",
    "start_job", "list_jobs", "job_status", "job_logs", "wait_job", "kill_job",
}  # fmt: skip
QUEUED = {
    "id": "op_1", "machineId": "m_1", "type": "start", "state": "queued",
    "phase": "waiting_for_slot",
}  # fmt: skip


def test_tool_list_matches_api_md(offline):
    rows = tool_rows(PAGE)
    tools = offline.tools()
    assert set(tools) <= set(rows)
    for name, tool in tools.items():
        schema = tool["inputSchema"]
        required, optional = row_arguments(PAGE, rows[name])
        assert set(schema["required"]) == required, name
        assert set(schema["properties"]) == required | optional, name
        assert tool["description"]


def test_create_machine_explains_how_to_select_secrets(offline):
    tool = offline.tools()["create_machine"]
    description = tool["description"]
    assert "Docker and Firecracker" in description
    assert "egress.mode" in description and "allowlist" in description
    assert "template hosts plus supplied hosts" in description
    assert "secret names" in description and "placeholders" in description
    assert "scope own cannot select secrets" in description
    assert {"egress", "secrets"} <= set(tool["inputSchema"]["properties"])


def test_page_arguments_parse_as_written():
    rows = tool_rows(PAGE)
    required, optional = row_arguments(PAGE, rows["create_machine"])
    assert required == set()
    assert {"name", "templateId", "failFast", "wait_seconds"} <= optional
    required, optional = row_arguments(PAGE, rows["update_machine"])
    assert required == {"machine"}
    assert {"deleteAfterSeconds", "metadata"} <= optional
    assert "vcpus" not in optional
    assert row_arguments(PAGE, rows["delete_machine"]) == (
        {"machine", "confirm"}, {"wait_seconds"},
    )  # fmt: skip


def test_scoped_server_hides_create_and_delete(scoped):
    tools = scoped.tools()
    assert set(tools) == SCOPED
    for tool in tools.values():
        assert "machine" not in tool["inputSchema"]["properties"]
        assert "machine" not in tool["inputSchema"]["required"]
    assert scoped.tool("get_machine")["name"] == "mine"
    for hidden in ("create_machine", "delete_machine", "list_machines", "get_host"):
        answer = scoped.ask("tools/call", name=hidden, arguments={})
        assert answer["error"]["code"] == -32602


def test_scoped_server_cannot_be_pointed_at_another_machine(scoped):
    refusal = scoped.refusal("stop_machine", machine="other")
    assert refusal["code"] == "unknown_field"


def test_scoped_server_stays_on_its_machine_through_a_rename(scoped):
    made = scoped.tool("get_machine")
    assert scoped.tool("update_machine", name="renamed")["id"] == made["id"]
    assert scoped.tool("stop_machine")["name"] == "renamed"


def test_refused_call_carries_code_and_next(agent):
    agent.tool("create_machine", name="t", desiredState="stopped")
    expected = {
        "not_found": ("get_machine", {"machine": "nope"}),
        "spec_not_allowed": ("create_machine", {"vcpus": 99}),
        "name_taken": ("create_machine", {"name": "t"}),
        "delete_confirmation_required": (
            "delete_machine", {"machine": "t", "confirm": "wrong"},
        ),
        "machine_not_running": ("resume_machine", {"machine": "t"}),
        "bad_request": ("create_machine", {"memMiB": 1}),
        "unknown_field": ("create_machine", {"memMib": 512}),
    }  # fmt: skip
    for code, (tool, arguments) in expected.items():
        refusal = agent.refusal(tool, **arguments)
        assert refusal["code"] == code, tool
        assert FIELDS <= set(refusal), tool
        assert refusal["next"].endswith(".")
    assert agent.refusal("get_machine", machine="nope")["requestId"].startswith("req_")


def test_wait_events_returns_at_the_first_event(agent, hostbox):
    last = agent.tool("wait_events", wait_seconds=0)["last"]
    maker = Agent(hostbox.env())
    made = {"name": "first", "desiredState": "stopped"}
    Timer(1, maker.tool, ("create_machine",), made).start()
    began = monotonic()
    answer = agent.tool("wait_events", after=last, wait_seconds=60)
    took = monotonic() - began
    maker.close()
    assert 0.5 < took < 30
    assert answer["events"][0]["kind"] == "machine_state"
    assert answer["last"] == answer["events"][-1]["seq"] > last


def test_wait_events_ends_empty_at_the_end_of_the_wait(agent):
    last = agent.tool("wait_events", wait_seconds=0)["last"]
    answer = agent.tool("wait_events", after=last, wait_seconds=1)
    assert answer == {"events": [], "last": last}


def test_wait_events_follows_one_machine(agent):
    made = {"desiredState": "stopped"}
    one = agent.tool("create_machine", name="one", **made)
    agent.tool("create_machine", name="two", **made)
    answer = agent.tool("wait_events", after=0, machine="one", wait_seconds=5)
    assert {event["machineId"] for event in answer["events"]} == {one["id"]}
    refusal = agent.refusal("wait_events", machine="nope", wait_seconds=1)
    assert refusal["code"] == "not_found"


def test_wait_events_polls_past_a_batch_of_other_machines(agent, hostbox):
    watched = agent.tool("create_machine", name="watched", desiredState="stopped")
    after = agent.tool("wait_events", wait_seconds=0)["last"]
    with closing(Store(hostbox.home / ".hostbox/hostbox.sqlite3")) as store:
        with store.transaction() as tx:
            for _ in range(BATCH):
                tx.append_event(datetime.now(UTC), "orphan_disk", {}, "m_other")
            kept = tx.append_event(datetime.now(UTC), "orphan_disk", {}, watched["id"])
    for _ in range(3):
        answer = agent.tool(
            "wait_events", after=after, machine="watched", wait_seconds=0
        )
        after = answer["last"]
        if answer["events"]:
            break
    assert [found["seq"] for found in answer["events"]] == [kept.seq]
    assert answer["last"] >= kept.seq


def test_get_pool_reads_the_pool(agent):
    agent.tool("create_machine", name="held")
    pool = agent.tool("get_pool")
    assert pool["slots"]["held"] == 1
    assert pool["invariantViolations"] == 0


def test_get_machine_metrics_has_no_samples_before_the_first_tick(agent):
    agent.tool("create_machine", name="held")
    assert agent.tool("get_machine_metrics", machine="held", since="2h") == {
        "samples": []
    }
    assert agent.refusal("get_machine_metrics", machine="nope")["code"] == "not_found"
    refusal = agent.refusal("get_machine_metrics", machine="held", since="25h")
    assert refusal["code"] == "bad_request"


def fill_the_pool(agent):
    for index in range(agent.tool("get_host")["pool"]["maxInstances"]):
        agent.tool("create_machine", name=f"m{index}")


def test_conflict_names_the_active_operation(agent):
    fill_the_pool(agent)
    queued = agent.tool("create_machine", name="t", wait_seconds=0)
    refusal = agent.refusal("stop_machine", machine="t")
    assert refusal["code"] == "operation_conflict"
    assert refusal["operationId"] == queued["id"]


def test_arguments_are_checked_before_anything_is_sent(offline):
    expected = {
        "bad_request": [
            ("get_machine", {}),
            ("get_machine", {"machine": 7}),
            ("delete_machine", {"machine": "t"}),
            ("start_machine", {"machine": "t", "wait_seconds": 601}),
            ("start_machine", {"machine": "t", "wait_seconds": -1}),
            ("start_machine", {"machine": "t", "wait_seconds": True}),
            ("get_operation", {"operation": "op_1", "wait_seconds": 31}),
            ("stop_machine", {"machine": "t", "timeout_seconds": 601}),
            ("list_machines", {"metadata": "k:v"}),
            ("hold_lease", {"machine": "t"}),
            ("hold_lease", {"machine": "t", "lease": "l", "ttl_seconds": 29}),
            ("hold_lease", {"machine": "t", "lease": "l", "ttl_seconds": 3601}),
            ("release_lease", {"lease": "l"}),
        ],
        "unknown_field": [("get_host", {"verbose": True})],
    }
    for code, calls in expected.items():
        for tool, arguments in calls:
            assert offline.refusal(tool, **arguments)["code"] == code, arguments
    closest = offline.refusal("start_machine", machine="t", wait_second=1)
    assert "wait_seconds" in closest["message"]


def test_wait_runs_out_into_the_operation_and_get_operation_picks_it_up(agent):
    operation = agent.tool("create_machine", name="t", wait_seconds=0)
    assert (operation["type"], operation["machineId"][:2]) == ("create", "m_")
    while operation["state"] not in ("succeeded", "failed"):
        operation = agent.tool(
            "get_operation", operation=operation["id"], wait_seconds=5
        )
    assert operation["machine"]["state"] == "running"
    gone = agent.tool("delete_machine", machine="t", confirm="t", wait_seconds=0)
    assert (gone["type"], gone["machineId"]) == ("delete", operation["machineId"])


def test_a_long_wait_holds_up_nothing_else(agent):
    fill_the_pool(agent)
    waiting = agent.send(
        "tools/call", name="create_machine",
        arguments={"name": "queued", "wait_seconds": 2},
    )  # fmt: skip
    assert agent.ask("ping")["result"] == {}
    assert agent.tool("get_machine", machine="m0")["state"] == "running"
    assert waiting not in agent.answers
    result = agent.answer(waiting)["result"]
    operation = json.loads(result["content"][0]["text"])
    assert (result["isError"], operation["state"]) == (False, "queued")


def test_list_tools_page_and_filter(agent):
    agent.tool("create_machine", name="a", metadata={"k": "v", "z": "y"})
    agent.tool("create_machine", name="b", desiredState="stopped")
    first = agent.tool("list_machines", limit=1)
    second = agent.tool("list_machines", limit=1, cursor=first["nextCursor"])
    seen = {first["machines"][0]["name"], second["machines"][0]["name"]}
    assert (seen, second["nextCursor"]) == ({"a", "b"}, None)
    labelled = agent.tool("list_machines", metadata={"k": "v", "z": "y"})
    assert [m["name"] for m in labelled["machines"]] == ["a"]
    stopped = agent.tool("list_machines", state="stopped")
    assert [m["name"] for m in stopped["machines"]] == ["b"]
    ops = agent.tool("list_operations", machine="a", state="succeeded", limit=1)
    assert [o["type"] for o in ops["operations"]] == ["create"]
    assert agent.tool("list_operations", state="queued")["operations"] == []


def test_suspend_then_resume(agent):
    agent.tool("create_machine", name="t")
    assert agent.tool("suspend_machine", machine="t")["state"] == "suspended"
    assert agent.tool("resume_machine", machine="t")["state"] == "running"


def test_stop_sends_its_grace_period(agent):
    agent.tool("create_machine", name="t")
    assert agent.tool("stop_machine", machine="t", timeout_seconds=0)["state"] == (
        "stopped"
    )


def client_answering(*answers):
    pending = list(answers)

    def reply(_):
        answer = pending.pop(0) if len(pending) > 1 else pending[0]
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)

    return Client("http://hostbox.test", "t", httpx.MockTransport(reply))


def run_start(client):
    return offered()["start_machine"].run(client, {"machine": "t", "wait_seconds": 1})


def test_a_failed_operation_is_refused_with_its_code():
    error = {
        "code": "start_failed", "message": "gave up", "retryable": True,
        "retryAfterSeconds": None,
    }  # fmt: skip
    client = client_answering(QUEUED, QUEUED | {"state": "failed", "error": error})
    with pytest.raises(HostboxError) as caught:
        run_start(client)
    assert (caught.value.code, caught.value.error["operationId"]) == (
        "start_failed", "op_1",
    )  # fmt: skip


def test_losing_hostboxd_during_a_wait_still_names_the_operation():
    client = client_answering(QUEUED, httpx.ConnectError("gone"))
    with pytest.raises(HostboxError) as caught:
        run_start(client)
    assert caught.value.code == "host_unavailable"
    assert caught.value.error["operationId"] == "op_1"


def test_exec_answers_a_failed_command_as_a_result(agent):
    agent.tool("create_machine", name="t")
    done = agent.tool("exec", machine="t", cmd="echo hi")
    assert (done["guestOutput"]["stdout"], done["exitCode"]) == ("hi\n", 0)
    spaced = agent.tool("exec", machine="t", argv=["echo", "a  b"])
    assert spaced["guestOutput"]["stdout"] == "a  b\n"
    failed = agent.tool("exec", machine="t", cmd="cat /data/nope")
    assert failed["exitCode"] == 1
    assert "No such file" in failed["guestOutput"]["stderr"]


def test_exec_passes_every_argument(agent):
    agent.tool("create_machine", name="t")
    said = agent.tool("exec", machine="t", cmd="pwd", cwd="/tmp")["guestOutput"]
    assert said["stdout"] == "/tmp\n"
    said = agent.tool("exec", machine="t", cmd="printenv A", envs={"A": "b"})
    assert said["guestOutput"]["stdout"] == "b\n"
    piped = agent.tool("exec", machine="t", cmd="cat", stdin="in")
    assert piped["guestOutput"]["stdout"] == "in"
    timed = agent.tool("exec", machine="t", cmd=COUNTER, timeout_seconds=1)
    assert (timed["exitCode"], timed["timedOut"]) == (124, True)


def test_exec_refusals_carry_the_code(agent):
    agent.tool("create_machine", name="t", desiredState="stopped")
    refusal = agent.refusal("exec", machine="nope", cmd="true")
    assert refusal["code"] == "not_found"
    assert set(refusal) == FIELDS | {"next"}
    assert agent.refusal("exec", machine="t")["code"] == "bad_request"
    refusal = agent.refusal("exec", machine="t", cmd="true", timeout_seconds=601)
    assert refusal["code"] == "bad_request"


def test_scoped_exec_stays_on_its_machine(scoped):
    assert scoped.tool("exec", cmd="echo hi")["guestOutput"]["stdout"] == "hi\n"
    refusal = scoped.refusal("exec", machine="other", cmd="true")
    assert refusal["code"] == "unknown_field"


def test_exec_gets_longer_than_the_clients_default_read():
    seen = {}

    def answer(request):
        seen.update(request.extensions["timeout"])
        return httpx.Response(200, json={"exitCode": 0})

    client = Client("http://x", "t", httpx.MockTransport(answer))
    offered()["exec"].run(client, {"machine": "t", "cmd": "x", "timeout_seconds": 600})
    assert seen["read"] > 600


def test_a_string_that_is_not_utf8_is_refused_before_anything_is_sent(offline):
    for tool, asked in (
        ("exec", {"machine": "t", "cmd": "cat", "stdin": "\udcb7"}),
        ("exec", {"machine": "t", "cmd": "echo \udcff"}),
        ("get_machine", {"machine": "\udcff"}),
        ("get_operation", {"operation": "\udcff"}),
    ):  # fmt: skip
        said = offline.refusal(tool, **asked)
        assert (said["code"], "UTF-8 text" in said["message"]) == ("bad_request", True)
