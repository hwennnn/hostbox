import json
import subprocess
import sys
from io import StringIO
from types import SimpleNamespace

import pytest

from hostbox.cli.guest import exec_body, run_body
from hostbox.cli.parser import build
from hostbox.runtime.fake import COUNTER, INTERLEAVED


@pytest.fixture
def machine(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    return hostbox


def test_exec_prints_output_and_exits_with_the_commands_code(machine):
    said = machine("exec", "t", "--", "uname", "-a")
    assert (said.returncode, said.stdout) == (0, "Linux fake\n")
    failed = machine("exec", "t", "--", "cat /data/nope")
    assert failed.returncode == 1
    assert "No such file" in failed.stderr


def test_one_argument_is_a_shell_string_and_several_are_an_exact_argv(machine):
    assert machine("exec", "t", "--", "echo a  b").stdout == "a b\n"
    assert machine("exec", "t", "--", "echo", "a  b").stdout == "a  b\n"


def test_exec_passes_its_flags(machine):
    said = machine("exec", "t", "--cwd", "/tmp", "--", "pwd")
    assert said.stdout == "/tmp\n"
    said = machine("exec", "t", "--env", "WHO=me", "--", "printenv WHO")
    assert said.stdout == "me\n"


def test_exec_timeout_exits_124(machine):
    assert machine("exec", "t", "--timeout", "1", "--", COUNTER).returncode == 124


def test_stream_prints_each_stream_to_its_own_place(machine):
    said = machine("exec", "t", "--stream", "--", INTERLEAVED)
    assert (said.returncode, said.stdout) == (0, "one\nthree\n")
    assert said.stderr == "two\n"
    failed = machine("exec", "t", "--stream", "--", "cat /data/nope")
    assert failed.returncode == 1


def test_json_prints_the_result_and_each_event(machine):
    said = machine("exec", "t", "--json", "--", "cat /data/nope")
    assert json.loads(said.stdout)["exitCode"] == said.returncode == 1
    said = machine("exec", "t", "--json", "--stream", "--", "echo hi")
    rows = [json.loads(line) for line in said.stdout.splitlines()]
    assert [row["event"] for row in rows] == ["stdout", "exit"]


def test_a_refused_exec_exits_as_any_refusal_does(machine):
    assert machine("exec", "nope", "--", "true").returncode == 4
    assert machine("exec", "nope", "--stream", "--", "true").returncode == 4
    assert machine("exec", "t", "--cwd", "/nope", "--", "true").returncode == 2
    assert machine("stop", "t").returncode == 0
    assert machine("exec", "t", "--", "true").returncode == 1
    assert machine("exec", "t", "--stream", "--", "true").returncode == 1


def test_a_cut_says_how_to_get_the_rest(machine):
    said = machine("exec", "t", "--", "head -c 2M /dev/zero")
    assert "--stream" in said.stderr


def test_stdin_flag_reads_ours(monkeypatch):
    monkeypatch.setattr(sys, "stdin", StringIO("héllo"))
    args = build().parse_args(["exec", "t", "--stdin", "--", "cat"])
    assert exec_body(args) == {"cmd": "cat", "stdin": "héllo"}


def test_run_creates_runs_and_deletes(hostbox):
    said = hostbox("run", "--", "echo", "hi")
    assert (said.returncode, said.stdout) == (0, "hi\n")
    assert "No machines" in hostbox("ls").stdout


def test_run_exits_with_the_commands_code_and_still_deletes(hostbox):
    assert hostbox("run", "--", "cat /data/nope").returncode == 1
    assert "No machines" in hostbox("ls").stdout
    assert hostbox("run", "--timeout", "1", "--", COUNTER).returncode == 124
    assert "No machines" in hostbox("ls").stdout


def test_run_keep_leaves_the_machine(hostbox):
    said = hostbox("run", "--keep", "--", "true")
    assert said.returncode == 0
    (kept,) = json.loads(hostbox("ls", "--json").stdout)["machines"]
    assert kept["name"] in said.stderr
    assert kept["deleteAt"] is None


def test_run_that_cannot_create_exits_125(hostbox):
    assert hostbox("run", "--template", "nope", "--", "true").returncode == 125


def test_a_refused_command_in_run_still_deletes(hostbox):
    assert hostbox("run", "--timeout", "601", "--", "true").returncode == 2
    assert "No machines" in hostbox("ls").stdout


def test_run_gives_the_machine_a_delete_deadline():
    args = SimpleNamespace(template="base", snapshot=None, timeout=60, keep=False)
    assert run_body(args)["deleteAfterSeconds"] > 60
    assert "deleteAfterSeconds" not in run_body(
        SimpleNamespace(template=None, snapshot=None, timeout=60, keep=True)
    )


def test_logs_lists_operations_oldest_first(machine):
    assert machine("stop", "t").returncode == 0
    said = machine("logs", "t")
    assert [line.split()[1] for line in said.stdout.splitlines()] == ["create", "stop"]
    assert "process 1" in said.stderr
    tail = machine("logs", "t", "--tail", "1").stdout.splitlines()
    assert [line.split()[1] for line in tail] == ["stop"]
    assert machine("logs", "nope").returncode == 4


def test_logs_follow_prints_what_comes_next(machine):
    follower = subprocess.Popen(
        [sys.executable, "-m", "hostbox", "logs", "t", "-f"], env=machine.env(),
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )  # fmt: skip
    try:
        assert " create " in follower.stdout.readline()
        assert machine("stop", "t").returncode == 0
        assert " stop " in follower.stdout.readline()
    finally:
        follower.terminate()
        follower.wait(10)
