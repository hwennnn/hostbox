import json


def state(hostbox):
    return json.loads(hostbox("get", "t", "--json").stdout)["state"]


def test_exec_push_pull_and_jobs_wake_a_stopped_machine(hostbox, tmp_path):
    assert hostbox("create", "--name", "t", "--stopped").returncode == 0
    assert hostbox("exec", "t", "--", "echo hi").stdout == "hi\n"
    sent, back = tmp_path / "sent", tmp_path / "back"
    sent.write_text("x")
    for words in (
        ("push", "t", str(sent), "/data/home/sent"),
        ("pull", "t", "/data/home/sent", str(back)),
        ("jobs", "ls", "t"),
    ):
        assert hostbox("stop", "t").returncode == 0
        assert hostbox(*words).returncode == 0, words
    assert back.read_text() == "x"
    assert state(hostbox) == "running"


def test_files_does_not_wake(hostbox):
    assert hostbox("create", "--name", "t", "--stopped").returncode == 0
    assert hostbox("files", "t").returncode == 1
    assert state(hostbox) == "stopped"


def test_a_wake_is_said_on_stderr_and_only_once(hostbox):
    assert hostbox("create", "--name", "t", "--stopped").returncode == 0
    ran = hostbox("exec", "t", "--", "echo hi")
    assert (ran.stdout, ran.stderr) == ("hi\n", "hostbox: t was stopped; started it\n")
    assert hostbox("exec", "t", "--", "echo hi").stderr == ""
    assert hostbox("suspend", "t").returncode == 0
    listed = hostbox("jobs", "ls", "t")
    assert listed.stderr == "hostbox: t was suspended; resumed it\n"
