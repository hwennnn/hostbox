import json
import subprocess
import sys

import pytest

from hostbox.cli import bench, parser
from hostbox.cli.main import main
from hostbox.client import keychain, tunnel
from hostbox.client.client import Client
from hostbox.client.hosts import save

SEEN = """
import json, sys
from hostbox.cli.main import main
try:
    main({argv!r})
finally:
    with open("seen.json", "w") as out:
        json.dump(sorted(sys.modules), out)
"""
# What exec, ls, and create import of hostbox: the parser, the client, and the
# command's module, and hostbox.host.opt, which puts a Mac's pinned Lima on PATH.
NEEDED = {"hostbox", *(f"hostbox.{name}" for name in (
    "cli cli.acting cli.commands cli.guest cli.main cli.parser cli.terminal client "
    "client.client client.hosts client.keychain client.tunnel client.wake dirs host "
    "host.opt"
).split())}  # fmt: skip
# httpx and what it imports to speak HTTP/1.1; httpcore looks for anyio.
OUTSIDE = {"anyio", "certifi", "h11", "httpcore", "httpx", "idna"}


def imported(rig, tmp_path, *argv):
    ran = subprocess.run(
        [sys.executable, "-c", SEEN.format(argv=list(argv))], env=rig.env(),
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    return ran, set(json.loads((tmp_path / "seen.json").read_text()))


@pytest.mark.parametrize("argv", [("exec", "m", "true"), ("ls",), ("create",)])
def test_a_command_imports_the_client_and_its_own_module_alone(
    hostbox, tmp_path, argv
):
    assert hostbox("create", "--name", "m").returncode == 0
    ran, seen = imported(hostbox, tmp_path, *argv)
    assert ran.returncode == 0, ran.stderr
    ours = {name for name in seen if name.partition(".")[0] == "hostbox"}
    assert ours <= NEEDED, sorted(ours - NEEDED)
    theirs = {name.partition(".")[0] for name in seen - ours}
    theirs -= {*sys.stdlib_module_names, "__main__", "_virtualenv"}
    assert theirs <= OUTSIDE, sorted(theirs - OUTSIDE)


@pytest.mark.parametrize("argv", [("--help",), ("exec",), ("--version",)])
def test_help_and_a_usage_error_import_no_client(hostbox, tmp_path, argv):
    ran, seen = imported(hostbox, tmp_path, *argv)
    assert ran.returncode == (2 if argv == ("exec",) else 0), ran.stderr
    assert not {x for x in seen if x.startswith(("hostbox.client", "httpx"))}


def test_the_parser_holds_copies_of_what_it_does_not_import():
    assert (tuple(parser.BENCH), parser.HERE) == (bench.CHOICES, tunnel.HERE)


EXEC = "POST /v1/machines/m/exec"
CASES = [
    ({"HOSTBOX_URL": "url"}, [EXEC]),  # the owner token this host keeps
    ({"HOSTBOX_HOST": "owner", "HOSTBOX_TOKEN": "agent"}, [EXEC]),  # a token given
    ({"HOSTBOX_HOST": "plain"}, [EXEC]),  # a saved host with no owner credential
    # One with an owner credential asks first whether the host still takes it, so
    # a revoked one falls back to the agent token before the command runs.
    ({"HOSTBOX_HOST": "owner"}, ["GET /v1/host", EXEC]),
]


def test_only_an_owner_credential_costs_a_request_before_the_command(
    hostbox, tmp_path, monkeypatch
):
    for name in ("HOSTBOX_URL", "HOSTBOX_TOKEN", "HOSTBOX_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(hostbox.home))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    handle = "owner-0123456789"
    made = hostbox("token", "create", handle, "--owner", "--expires", "9d", "--json")
    owner = json.loads(made.stdout)["token"]
    agent = json.loads(hostbox("token", "create", "agent", "--json").stdout)["token"]
    install = Client(hostbox.url, owner).host()["installId"]
    assert keychain.stored(f"file:{handle}", keychain.Kept(owner, hostbox.url, install))
    save("plain", hostbox.url, agent, install)
    save("owner", hostbox.url, agent, install, owner=f"file:{handle}")
    assert hostbox("create", "--name", "m", HOSTBOX_TOKEN=agent).returncode == 0
    sent, once = [], Client._once
    monkeypatch.setattr(Client, "_once", lambda self, method, path, *more, **given: (
        sent.append(f"{method} {path}") or once(self, method, path, *more, **given)
    ))  # fmt: skip
    given = {"url": hostbox.url, "agent": agent}
    for env, requests in CASES:
        with monkeypatch.context() as each:
            for name, value in env.items():
                each.setenv(name, given.get(value, value))
            sent.clear()
            assert main(["exec", "m", "--", "true"]) == 0
            assert sent == requests, env
