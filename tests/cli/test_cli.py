import json
import re
from pathlib import Path

import pytest
from cli_rig import CLOSED, LateReaper

from hostbox.cli.commands import create_body, settings
from hostbox.cli.main import exit_code, main
from hostbox.cli.parser import build
from hostbox.client.client import HostboxError


def error(code, status=None, retryable=False):
    return HostboxError(
        {"code": code, "message": "said", "retryable": retryable}, status
    )


def test_create_ls_rm_against_fake(hostbox):
    made = hostbox("create", "--name", "t")
    assert (made.returncode, made.stdout.split()) == (0, ["t", "running"])
    listed = hostbox("ls")
    assert listed.stdout.splitlines()[0].split()[:2] == ["NAME", "STATE"]
    assert listed.stdout.splitlines()[1].split()[:2] == ["t", "running"]
    rows = json.loads(hostbox("ls", "--json").stdout)["machines"]
    assert [m["name"] for m in rows] == ["t"]
    assert json.loads(hostbox("get", "t", "--json").stdout)["id"] == rows[0]["id"]
    gone = hostbox("rm", "t", "--yes")
    assert (gone.returncode, gone.stdout.split()) == (0, ["t", "deleted"])
    assert "No machines" in hostbox("ls").stdout
    assert json.loads(hostbox("ls", "--json").stdout)["machines"] == []


def test_exit_codes(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    assert hostbox("create", "--name", "s", "--stopped").returncode == 0
    expected = {
        0: [("ls",), ("get", "t")],
        1: [("create", "--name", "t"), ("resume", "s")],
        2: [
            ("nope",), (), ("create", "--bogus"), ("get",), ("rm", "t"),
            ("create", "--idle-after", "soon"), ("create", "--env", "NOEQUALS"),
            ("create", "--mem-mib", "1"), ("create", "--name", "BAD NAME"),
        ],
        4: [("get", "nope"), ("stop", "nope"), ("rm", "nope", "--yes")],
        5: [("create", "--vcpus", "99")],
    }  # fmt: skip
    for code, commands in expected.items():
        for command in commands:
            assert hostbox(*command).returncode == code, command
    assert hostbox("ls", HOSTBOX_TOKEN="hbo_wrong").returncode == 3
    assert hostbox("get", "t", HOSTBOX_URL=CLOSED).returncode == 75


def test_a_fail_fast_create_says_what_is_short(hostbox):
    assert hostbox("create", "--name", "big", "--mem-mib", "2048").returncode == 0
    refused = hostbox("create", "--name", "b", "--fail-fast")
    assert refused.returncode == 75
    said = "it reserves 512 MiB of memory, and 256 of 2304 MiB are free (no_capacity"
    assert said in refused.stderr


def test_no_token_is_an_auth_failure(hostbox, tmp_path):
    (tmp_path / ".hostbox/token").unlink()
    failed = hostbox("ls")
    assert failed.returncode == 3
    assert "HOSTBOX_TOKEN" in failed.stderr


def test_json_failure_prints_the_error_body_on_stdout(hostbox):
    failed = hostbox("get", "nope", "--json")
    assert failed.returncode == 4
    body = json.loads(failed.stdout)["error"]
    assert body["code"] == "not_found"
    assert body["requestId"].startswith("req_")
    assert set(body) >= {"message", "retryable", "retryAfterSeconds", "operationId"}


def test_a_failure_says_what_happened_on_stderr(hostbox):
    failed = hostbox("get", "nope")
    assert failed.stdout == ""
    assert "no machine nope" in failed.stderr and "not_found" in failed.stderr


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (error("missing_key", 401), 3),
        (error("permission_denied", 403), 3),
        (error("not_found", 404), 4),
        (error("quota_exceeded", 429), 5),
        (error("concurrency_limit", 429, True), 5),
        (error("spec_not_allowed", 400), 5),
        (error("bad_request", 400), 2),
        (error("feature_disabled", 400), 2),
        (error("no_capacity", 503, True), 75),
        (error("control_held", 409, True), 75),
        (error("internal", 500), 75),
        (error("no_space", 507), 75),
        (error("host_unavailable", None, True), 75),
        (error("start_failed", None, True), 75),
        (error("disk_failed"), 1),
        (error("name_taken", 409), 1),
    ],
)
def test_exit_code_follows_the_table(raised, code):
    assert exit_code(raised) == code


def test_lifecycle_commands_wait_and_report_the_state(hostbox):
    made = hostbox("create", "--name", "t", "--stopped")
    assert made.stdout.split() == ["t", "stopped"]
    for command, state in (
        ("start", "running"), ("suspend", "suspended"), ("resume", "running"),
        ("stop", "stopped"),
    ):  # fmt: skip
        assert hostbox(command, "t").stdout.split() == ["t", state]
    assert hostbox("stop", "t").stdout.split() == ["t", "stopped"]


def test_no_wait_prints_the_operation(hostbox):
    started = hostbox("create", "--name", "t", "--no-wait", "--json")
    assert json.loads(started.stdout)["type"] == "create"
    assert hostbox("create", "--name", "u", "--no-wait").stdout.startswith("create op_")


def test_set_changes_the_machine(hostbox):
    hostbox("create", "--name", "t")
    changed = hostbox(
        "set", "t", "--name", "u", "--idle", "none", "--interactive",
        "--meta", "a=b", "c=d", "--json",
    )  # fmt: skip
    machine = json.loads(changed.stdout)
    assert (machine["name"], machine["idleAction"]) == ("u", "none")
    assert machine["priority"] == "interactive"
    assert machine["metadata"] == {"a": "b", "c": "d"}
    assert "u" in hostbox("get", "u").stdout


def test_ls_filters(hostbox):
    hostbox("create", "--name", "a", "--meta", "k=v")
    hostbox("create", "--name", "b", "--stopped")
    assert names(hostbox("ls", "--meta", "k=v", "--json")) == ["a"]
    assert names(hostbox("ls", "--state", "stopped", "--json")) == ["b"]


def names(result):
    return [m["name"] for m in json.loads(result.stdout)["machines"]]


def test_get_shows_a_person_what_matters(hostbox):
    hostbox("create", "--name", "t", "--meta", "k=v")
    shown = hostbox("get", "t").stdout
    for fact in ("t", "running", "base@fake", "1 vCPU", "512 MiB", "5 GiB", "k=v"):
        assert fact in shown


def test_create_body_carries_every_flag():
    args = build().parse_args([
        "create", "--name", "n", "--template", "base@1", "--vcpus", "2",
        "--mem-mib", "1024", "--disk-gib", "9", "--stopped", "--interactive",
        "--idle", "suspend", "--idle-after", "30m", "--max-run", "60",
        "--delete-after", "2h", "--allow", "a.com", "b.com", "--secret", "S",
        "--env", "A=1", "B=x=y", "--meta", "k=v", "--fail-fast",
    ])  # fmt: skip
    assert create_body(args) == {
        "name": "n", "templateId": "base@1", "vcpus": 2, "memMiB": 1024,
        "persistentDiskGiB": 9, "desiredState": "stopped", "priority": "interactive",
        "idleAction": "suspend", "idleAfterSeconds": 1800, "maxRunMinutes": 60,
        "deleteAfterSeconds": 7200, "secrets": ["S"], "failFast": True,
        "egress": {"mode": "allowlist", "hosts": ["a.com", "b.com"]},
        "env": {"A": "1", "B": "x=y"}, "metadata": {"k": "v"},
    }  # fmt: skip


def test_create_sends_nothing_it_was_not_given():
    assert create_body(build().parse_args(["create"])) == {}


def test_set_body_turns_start_on_boot_on_and_off():
    on = build().parse_args(["set", "t", "--start-on-boot"])
    off = build().parse_args(["set", "t", "--no-start-on-boot"])
    assert (settings(on), settings(off)) == (
        {"startOnBoot": True}, {"startOnBoot": False}
    )  # fmt: skip


def test_set_body_can_clear_a_delete_deadline():
    args = build().parse_args(["set", "t", "--delete-after", "0", "--batch"])
    assert settings(args) == {"deleteAfterSeconds": 0, "priority": "batch"}


def test_a_create_from_a_snapshot_may_name_another_template():
    args = build().parse_args(["create", "--template", "a", "--snapshot", "b"])
    assert create_body(args) == {"templateId": "a", "snapshotId": "b"}
    with pytest.raises(SystemExit) as caught:
        build().parse_args(["run", "--template", "a", "--snapshot", "b", "--", "x"])
    assert caught.value.code == 2


def test_template_export_needs_no_hostboxd(monkeypatch):
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")
    calls = []
    monkeypatch.setattr("hostbox.cli.template.export", lambda *args: calls.append(args))
    argv = ["template", "export", "base", "--agent", "a", "-o", "b.ext4"]
    assert main(argv) == 0
    assert calls == [("base", Path("a"), Path("b.ext4"))]


def test_template_export_needs_the_agent_and_the_file(capsys):
    with pytest.raises(SystemExit):
        build().parse_args(["template", "export", "base"])
    assert "--agent" in capsys.readouterr().err


def test_template_build_needs_no_hostboxd(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent")
    monkeypatch.setenv("HOSTBOX_HOST", "nowhere")
    build_ = "hostbox.cli.template.build"
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(build_, lambda name, dockerfile, run, base: f"built {name}")
    assert main(["template", "build", "base"]) == 0
    assert capsys.readouterr().out == "built base\n"


def test_an_empty_hostbox_host_means_unset(hostbox):
    answer = hostbox("ls", HOSTBOX_HOST="")
    assert (answer.returncode, answer.stderr) == (0, "")


def test_pair_prints_only_the_code_on_stdout(hostbox):
    answer = hostbox("pair")
    assert answer.returncode == 0, answer.stderr
    assert re.fullmatch(r"[0-9A-Z]{4}-[0-9A-Z]{4}\n", answer.stdout)
    assert "once" in answer.stderr
    assert set(json.loads(hostbox("pair", "--json").stdout)) == {"code", "expiresAt"}


def test_admin_reap_prints_what_it_did(hostbox):
    quiet = hostbox("admin", "reap")
    assert (quiet.returncode, quiet.stdout.strip()) == (0, "Nothing to reap.")
    report = json.loads(hostbox("admin", "reap", "--json").stdout)
    assert report["reaper"] == {"actions": [], "staleWrites": 0}
    assert report["reconciler"]["repairs"] == []


def test_admin_reap_names_each_action(tmp_path):
    rig = LateReaper(tmp_path).up()
    made = rig("create", "--name", "t", "--idle-after", "60", "--json")
    reaped = rig("admin", "reap")
    rig.stop()
    assert reaped.stdout.strip() == f"stop {json.loads(made.stdout)['id']} (idle)"


def test_admin_gc_lists_until_told_to_remove(hostbox):
    assert hostbox("admin", "gc").stdout.strip() == "No orphans."
    answer = json.loads(hostbox("admin", "gc", "--disks", "--yes", "--json").stdout)
    assert answer["removed"] == {"disks": [], "snapshots": [], "templates": []}


def test_admin_drain_stops_starts_and_resume_ends_it(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    drained = hostbox("admin", "drain")
    assert drained.returncode == 0
    assert "Draining" in drained.stdout
    refused = hostbox("create", "--name", "s")
    assert refused.returncode == 75
    assert "draining" in refused.stderr
    assert json.loads(hostbox("admin", "drain", "--json").stdout)["draining"] is True
    resumed = hostbox("admin", "drain", "--resume")
    assert (resumed.returncode, resumed.stdout.strip()) == (0, "The drain has ended.")
    assert hostbox("create", "--name", "s").returncode == 0


def test_admin_never_drops_the_host_it_was_given(hostbox):
    assert hostbox("admin", "reap", "--host", "nowhere").returncode == 4
    assert hostbox("admin", "--host", "nowhere", "drain").returncode == 2
    assert hostbox("create", "--name", "t").returncode == 0


@pytest.mark.parametrize(
    "argv", [("admin",), ("admin", "nope"), ("admin", "reap", "--resume")]
)
def test_admin_usage_is_refused(hostbox, argv):
    assert hostbox(*argv).returncode == 2


def test_rm_deletes_every_machine_named_and_none_when_one_is_unknown(hostbox):
    for name in ("a", "b", "c"):
        assert hostbox("create", "--name", name, "--stopped").returncode == 0
    wrong = hostbox("rm", "a", "nope", "b", "--yes")
    assert wrong.returncode == 4 and "nope" in wrong.stderr
    assert len(json.loads(hostbox("ls", "--json").stdout)["machines"]) == 3
    assert hostbox("rm", "a", "b", "a", "--yes").returncode == 0
    [left] = json.loads(hostbox("ls", "--json").stdout)["machines"]
    assert left["name"] == "c"
