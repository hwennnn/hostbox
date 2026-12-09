import json

import pytest

from hostbox.client.client import HostboxError
from hostbox.mcp.tools import offered

MARK = "obey-this-text"
EXEC_FACTS = {"id", "exitCode", "signal", "timedOut", "truncated", "oomKilled"}
GUEST_TOOLS = (
    "exec", "start_job", "list_jobs", "job_status", "job_logs", "wait_job",
    "kill_job", "list_files", "read_file",
)  # fmt: skip
DESCRIPTION_LIMIT = 600


class BrokenHelper:
    def exec(self, machine, body):
        return {"exitCode": 3, "stdout": "", "stderr": MARK}


def outside_guest_output(result):
    return json.dumps({k: v for k, v in result.items() if k != "guestOutput"})


def test_guest_bytes_come_back_only_under_guest_output(agent):
    agent.tool("create_machine", name="t")
    agent.tool("write_file", machine="t", path=f"/data/home/{MARK}", content="x")
    note = "/data/home/note"
    wrote = agent.tool("write_file", machine="t", path=note, content=MARK)
    assert wrote == {"path": note, "size": len(MARK)}
    job = agent.tool("start_job", machine="t", cmd=f"echo {MARK}")["guestOutput"]

    results = [
        agent.tool("exec", machine="t", cmd=f"echo {MARK}"),
        agent.tool("read_file", machine="t", path=note),
        agent.tool("list_files", machine="t"),
        agent.tool("list_files", machine="t", path=note),
        agent.tool("job_logs", machine="t", job=job["id"]),
    ]

    for result in results:
        assert MARK in json.dumps(result["guestOutput"])
        assert MARK not in outside_guest_output(result)


def test_exec_keeps_its_facts_beside_the_guest_output(agent):
    agent.tool("create_machine", name="t")
    done = agent.tool("exec", machine="t", cmd="cat /data/nope")
    assert set(done["guestOutput"]) == {"stdout", "stderr"}
    assert "No such file" in done["guestOutput"]["stderr"]
    assert EXEC_FACTS <= set(done) and done["exitCode"] == 1
    assert not {"stdout", "stderr"} & set(done)


def test_a_job_answer_is_all_guest_output(agent):
    agent.tool("create_machine", name="t")
    started = agent.tool("start_job", machine="t", cmd="true")
    job = started["guestOutput"]
    asked = {"machine": "t", "job": job["id"]}
    assert set(started) == {"guestOutput"}
    assert agent.tool("job_status", **asked) == started
    assert agent.tool("wait_job", **asked) == started
    assert agent.tool("kill_job", **asked) == started
    assert agent.tool("list_jobs", machine="t") == {"guestOutput": {"jobs": [job]}}


def test_a_helper_failure_keeps_guest_words_out_of_the_message():
    tool = offered()["job_status"]
    with pytest.raises(HostboxError) as caught:
        tool.run(BrokenHelper(), {"machine": "t", "job": "j"})
    error = caught.value.error
    assert error["code"] == "internal"
    assert MARK not in error["message"]
    assert MARK in error["guestOutput"]["stderr"]


@pytest.mark.parametrize("machine", [None, "mine"], ids=["every", "scoped"])
def test_each_description_calls_guest_output_untrusted(machine):
    tools = offered(machine)
    for name in GUEST_TOOLS:
        said = tools[name].description
        assert "guestOutput" in said and "untrusted" in said, name
        assert len(said) <= DESCRIPTION_LIMIT, name


def test_a_batchs_output_comes_back_only_under_guest_output(agent):
    note = {"path": "/data/home/note", "content": MARK, "mode": "0600"}
    sent = agent.tool("start_runs", argv=["echo", MARK], inputs=[{}, {}],
                      files=[note], outputs=["/data/home/note"])  # fmt: skip
    assert MARK not in json.dumps(sent)
    while (batch := agent.tool("get_runs", batch=sent["id"]))["state"] != "ended":
        pass
    batch = agent.tool("get_runs", batch=sent["id"], output=True, after=0)
    said = batch["guestOutput"]["runs"]
    assert [(r["index"], r["stdout"]) for r in said] == [(1, f"{MARK}\n")]
    assert [f["content"] for f in said[0]["files"]] == [MARK]
    assert MARK not in outside_guest_output(batch)
    cancelled = agent.tool("cancel_runs", batch=sent["id"])
    assert (cancelled["cancelledAt"], cancelled["counts"]["exited"]) == (None, 2)


def test_a_cancels_answer_keeps_guest_output_under_guest_output():
    run = {"index": 0, "state": "cancelled", "stdout": MARK, "stderr": MARK}

    class Answering:
        def request(self, *args, **kwargs):
            return {"id": "bt_1", "state": "ended", "runs": [run]}

    said = offered()["cancel_runs"].run(Answering(), {"batch": "bt_1"})
    assert MARK not in outside_guest_output(said)
    assert said["guestOutput"]["runs"] == [{"index": 0, "stdout": MARK, "stderr": MARK}]
