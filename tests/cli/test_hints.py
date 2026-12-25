"""A refusal names the flag that was typed and the command to run next, on stderr."""

import json
import subprocess
import sys
from argparse import Namespace
from threading import Timer

import pytest
from cli_rig import CLOSED, Rig

from hostbox.cli import hints, service
from hostbox.cli.parser import build
from hostbox.client.client import HostboxError, made_here
from hostbox.dirs import Dirs


@pytest.fixture(scope="module")
def there(tmp_path_factory):
    rig = Rig(tmp_path_factory.mktemp("hints")).up()
    assert rig("create", "--name", "a", "--mem-mib", "256").returncode == 0
    yield rig
    rig.stop()


NEXT = [
    (("exec", "nope", "--", "true"), 4, "hostbox ls lists the machines"),
    (("snapshot", "rm", "nope", "--yes"), 4, "hostbox snapshot ls lists the snapshots"),
    (("jobs", "logs", "a", "nope"), 4, "hostbox jobs ls a lists its jobs"),
    (("create", "--name", "a"), 1, "pick another name; hostbox ls lists those in use"),
]


@pytest.mark.parametrize(("typed", "code", "said"), NEXT)
def test_a_refusal_ends_with_the_command_to_run_next(there, typed, code, said):
    refused = there(*typed)
    assert refused.returncode == code
    assert refused.stderr.splitlines()[-1] == f"next: {said}"


def test_json_keeps_the_error_body_alone(there):
    refused = there("get", "nope", "--json")
    assert refused.stderr == "" and "next" not in json.loads(refused.stdout)["error"]


def test_a_wrong_token_says_which_one_to_change(there):
    refused = there("ls", HOSTBOX_TOKEN="hbo_wrong")
    assert "next: unset HOSTBOX_TOKEN" in refused.stderr


FLAGS = [
    (("--name", "Bad Name"), "--name: must be lowercase letters, digits, and dashes"),
    (("--disk-gib", "90"), "--disk-gib is 90; this host allows at most 20"),
    (("--mem-mib", "1"), "--mem-mib: must be greater than or equal to 256"),
    (("--allow", "pypi.org", "https://x.y"), "--allow https://x.y: must be a host"),
    (("--env", "a b=1"), "--env a b: must be a name of letters"),
]


@pytest.mark.parametrize(("typed", "said"), FLAGS)
def test_a_bad_value_names_the_flag_and_not_the_apis_field(there, typed, said):
    refused = there("create", *typed)
    assert refused.stderr.startswith(f"hostbox: {said}"), refused.stderr
    assert "pattern" not in refused.stderr


def test_a_name_that_is_no_flag_keeps_its_field_and_loses_the_pattern(there):
    refused = there("token", "create", "Bad Name").stderr
    assert refused.startswith("hostbox: name: must be lowercase letters"), refused


SIDES = ("pull", "a", "out.txt"), ("push", "a", __file__, "x")


@pytest.mark.parametrize("typed", SIDES)
def test_a_path_in_the_machine_that_is_not_whole_says_which_side(there, typed):
    refused = there(*typed)
    assert refused.returncode == 2
    assert "is the machine's side, which starts with /, such as /" in refused.stderr


def test_logs_says_what_it_shows_and_where_output_is(there):
    said = there("logs", "a").stderr
    assert "hostbox's own steps for a" in said and "hostbox jobs start" in said


@pytest.mark.parametrize("stream", [(), ("--stream",)])
def test_no_hostboxd_says_how_to_start_one_and_exits_75(there, stream):
    """An exec that reached nothing ran nothing, so it is as retryable as a list."""
    for typed in (("ls",), ("exec", "a", *stream, "--", "true")):
        refused = there(*typed, HOSTBOX_URL=CLOSED)
        assert refused.returncode == 75, typed
        assert "hostbox hosts ls" in refused.stderr
        assert "sudo" not in refused.stderr


def test_a_token_at_its_limit_says_how_many_and_two_ways_on(there):
    made = there("token", "create", "one", "--max-machines", "1", "--json")
    token = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
    assert there("create", "--name", "o", "--mem-mib", "256", **token).returncode == 0
    refused = there("create", "--name", "p", **token)
    assert refused.returncode == 5
    assert "machine limit is reached: it holds 1 of 1" in refused.stderr
    assert "or ask the host owner for more room" in refused.stderr


def test_a_create_in_the_queue_says_what_it_waits_for(there):
    assert there("create", "--name", "big", "--mem-mib", "1280").returncode == 0
    waits = subprocess.Popen(
        [sys.executable, "-m", "hostbox", "create", "--name", "w", "--mem-mib", "1024"],
        env=there.env(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    silent = Timer(20, waits.kill)  # readline would wait for ever
    silent.start()
    said = waits.stderr.readline()
    silent.cancel()
    assert "no room yet" in said and "of 2304 MiB" in said, said
    assert there("stop", "big").returncode == 0
    out, more = waits.communicate(timeout=60)
    assert (out, more, waits.returncode) == ("w running\n", "", 0)
    for name in ("big", "w"):
        assert there("rm", name, "--yes").returncode == 0


def after(monkeypatch, tmp_path, argv, code, said, status=None):
    """The line on a host with an installed hostbox."""
    monkeypatch.setattr(hints, "INSTALL", Dirs(tmp_path, tmp_path, tmp_path))
    error = HostboxError(made_here(code, said, False), status)
    return hints.lines(error, build(argv).parse_args(argv), "sudo hostbox " + argv[0])


def test_on_the_host_an_owners_command_is_given_again_with_sudo(monkeypatch, tmp_path):
    said = "a token of scope own may not call GET /v1/admin/audit"
    line = after(monkeypatch, tmp_path, ["audit"], "permission_denied", said, 403)
    assert line == "\nnext: sudo hostbox audit runs this as the host's owner"


def test_suspend_where_it_cannot_names_what_keeps_the_disk(monkeypatch, tmp_path):
    said = "this host's runtime cannot suspend"
    argv = ["suspend", "a"]
    line = after(monkeypatch, tmp_path, argv, "unsupported_on_runtime", said, 409)
    assert "next: hostbox stop a frees its memory and keeps /data" in line


def test_down_on_an_installed_host_says_sudo_at_once(monkeypatch, tmp_path, capsys):
    """It said to join a group first, and only then that it takes root."""
    here = Dirs(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(service, "INSTALL", here)
    monkeypatch.setattr(service, "dirs", lambda: here)
    monkeypatch.setattr(service.os, "geteuid", lambda: 501)
    for key in (*service.NAMES, "HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert service.down(None, Namespace(keep=True, json=False)) == 3
    assert "sudo hostbox down --keep" in capsys.readouterr().err


@pytest.mark.parametrize("key", ["HOST", "URL", "TOKEN", "CONFIG_DIR"])
def test_installed_down_avoids_sudo(monkeypatch, tmp_path, capsys, key):
    here = Dirs(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(service, "INSTALL", here)
    monkeypatch.setattr(service, "dirs", lambda: here)
    monkeypatch.setattr(service.os, "geteuid", lambda: 501)
    monkeypatch.setenv(f"HOSTBOX_{key}", "private")
    assert service.down(None, Namespace(keep=True, json=False)) == 3
    said = capsys.readouterr().err
    assert "sudo" not in said and "private" not in said
