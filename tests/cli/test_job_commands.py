import json

import pytest

from hostbox.runtime.fake import COUNTER


@pytest.fixture
def machine(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    return hostbox


def started(hostbox, *words):
    said = hostbox("jobs", "start", "t", *words)
    assert (said.returncode, said.stderr) == (0, "")
    return said.stdout.split()


def test_start_then_ls_shows_the_job(machine):
    id, status = started(machine, "--", COUNTER)
    assert (id[:4], status) == ("job_", "running")
    assert machine("jobs", "ls", "t").stdout == f"{id} running\n"


def test_ls_of_no_jobs_prints_nothing(machine):
    assert machine("jobs", "ls", "t").stdout == ""


def test_start_passes_the_directory_and_the_variables(machine):
    id, _ = started(machine, "--cwd", "/tmp", "--", "pwd")
    assert machine("jobs", "logs", "t", id).stdout == "/tmp\n"
    id, _ = started(machine, "--env", "A=b", "--", "printenv", "A")
    assert machine("jobs", "logs", "t", id).stdout == "b\n"


def test_wait_exits_with_the_commands_code(machine):
    id, status = started(machine, "--", "cat", "/data/none")
    said = machine("jobs", "wait", "t", id)
    assert (status, said.returncode) == ("exited(1)", 1)
    assert said.stdout == f"{id} exited(1)\n"
    id, _ = started(machine, "--", "echo hi")
    assert machine("jobs", "wait", "t", id).returncode == 0


def test_a_wait_that_runs_out_exits_124(machine):
    id, _ = started(machine, "--", COUNTER)
    said = machine("jobs", "wait", "t", id, "--timeout", "0")
    assert (said.returncode, said.stdout) == (124, f"{id} running\n")


def test_a_lost_job_says_so_and_fails(machine):
    id, _ = started(machine, "--", COUNTER)
    assert machine("stop", "t").returncode == 0
    assert machine("start", "t").returncode == 0
    for words in (("wait", "t", id), ("logs", "t", id, "-f")):
        said = machine("jobs", *words)
        assert said.returncode == 1
        assert "lost" in said.stderr


def test_follow_prints_the_log_and_exits_with_the_commands_code(machine):
    id, _ = started(machine, "--", "echo hi")
    said = machine("jobs", "logs", "t", id, "-f")
    assert (said.returncode, said.stdout) == (0, "hi\n")
    id, _ = started(machine, "--", "cat", "/data/none")
    said = machine("jobs", "logs", "t", id, "-f")
    assert said.returncode == 1


def test_kill_sends_the_signal_named(machine):
    id, _ = started(machine, "--", COUNTER)
    said = machine("jobs", "kill", "t", id, "--signal", "KILL")
    assert (said.returncode, said.stdout) == (0, f"{id} exited(137)\n")
    id, _ = started(machine, "--", COUNTER)
    assert machine("jobs", "kill", "t", id).stdout == f"{id} exited(143)\n"


def test_refusals_exit_as_the_table_says(machine):
    assert machine("jobs", "wait", "t", "none").returncode == 4
    assert machine("jobs", "kill", "t", "none", "--signal", "NOPE").returncode == 2


def test_json_is_the_object(machine):
    id, _ = started(machine, "--", "echo hi")
    done = {"id": id, "status": "exited(0)"}
    assert json.loads(machine("jobs", "ls", "t", "--json").stdout) == {"jobs": [done]}
    assert json.loads(machine("jobs", "wait", "t", id, "--json").stdout) == done
    said = machine("jobs", "logs", "t", id, "--json").stdout
    assert json.loads(said) == {"id": id, "log": "hi\n"}
    said = machine("jobs", "logs", "t", id, "-f", "--json").stdout.splitlines()
    assert [json.loads(line) for line in said] == [{"log": "hi\n"}, done]
