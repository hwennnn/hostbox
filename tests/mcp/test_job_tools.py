import json

from hostbox.runtime.fake import COUNTER


def test_a_job_can_be_started_and_read_back(agent):
    agent.tool("create_machine", name="t")
    started = agent.tool("start_job", machine="t", cmd="echo hi")
    job = started["guestOutput"]
    assert job["status"] == "exited(0)"
    asked = {"machine": "t", "job": job["id"]}
    assert agent.tool("job_status", **asked) == started
    assert agent.tool("list_jobs", machine="t")["guestOutput"] == {"jobs": [job]}
    said = agent.tool("job_logs", **asked)["guestOutput"]
    assert said == {"id": job["id"], "log": "hi\n"}
    assert agent.tool("job_logs", **asked, tail=0)["guestOutput"]["log"] == ""


def test_start_job_passes_every_argument(agent):
    agent.tool("create_machine", name="t")
    job = agent.tool("start_job", machine="t", argv=["pwd"], cwd="/tmp")["guestOutput"]
    said = agent.tool("job_logs", machine="t", job=job["id"])["guestOutput"]
    assert said["log"] == "/tmp\n"
    job = agent.tool("start_job", machine="t", cmd="printenv A", envs={"A": "b"})
    said = agent.tool("job_logs", machine="t", job=job["guestOutput"]["id"])
    assert said["guestOutput"]["log"] == "b\n"


def test_a_wait_that_runs_out_answers_running(agent):
    agent.tool("create_machine", name="t")
    job = agent.tool("start_job", machine="t", cmd=COUNTER)
    id = job["guestOutput"]["id"]
    assert agent.tool("wait_job", machine="t", job=id, wait_seconds=0) == job


def test_kill_job_ends_a_job_that_wait_job_is_waiting_on(agent):
    agent.tool("create_machine", name="t")
    job = agent.tool("start_job", machine="t", cmd=COUNTER)["guestOutput"]["id"]
    waiting = agent.send(
        "tools/call", name="wait_job", arguments={"machine": "t", "job": job}
    )
    killed = agent.tool("kill_job", machine="t", job=job, signal="KILL")
    assert killed["guestOutput"]["status"] == "exited(137)"
    answer = json.loads(agent.answer(waiting)["result"]["content"][0]["text"])
    assert answer == killed


def test_job_refusals_carry_the_code(agent):
    agent.tool("create_machine", name="t")
    assert agent.refusal("job_status", machine="t", job="none")["code"] == "not_found"
    refused = agent.refusal("kill_job", machine="t", job="none", signal="NOPE")
    assert refused["code"] == "bad_request"
    for command in ({}, {"cmd": "x", "argv": ["x"]}):
        assert agent.refusal("start_job", machine="t", **command)["code"] == (
            "bad_request"
        )


def test_job_arguments_are_checked_before_anything_is_sent(offline):
    asked = {"machine": "t", "job": "j"}
    assert offline.refusal("wait_job", **asked, wait_seconds=601)["code"] == (
        "bad_request"
    )
    assert offline.refusal("job_logs", **asked, tail=-1)["code"] == "bad_request"
    assert offline.refusal("job_status", machine="t")["code"] == "bad_request"


def test_scoped_job_tools_stay_on_the_machine(scoped):
    job = scoped.tool("start_job", cmd="echo hi")
    assert scoped.tool("list_jobs")["guestOutput"] == {"jobs": [job["guestOutput"]]}
    assert scoped.refusal("list_jobs", machine="other")["code"] == "unknown_field"
