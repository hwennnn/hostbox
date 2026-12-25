import os
import pty
import re
import select
import subprocess
import sys
from pathlib import Path
from time import monotonic

from hostbox.cli.parser import build
from hostbox.store.store import Store

VALUE = "sk-the-real-value-0123456789"
HOST = ("--host", "api.anthropic.com")


def put(hostbox, *argv, value=VALUE):
    return subprocess.run(
        [sys.executable, "-m", "hostbox", "secrets", "set", *argv], input=value,
        env=hostbox.env(), capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def typed(hostbox, argv, answer: str, after: bytes) -> tuple[int, str]:
    """Runs on a terminal, and types the answer once the prompt is shown."""
    screen, side = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "hostbox", *argv], env=hostbox.env(),
        stdin=side, stdout=side, stderr=side, start_new_session=True,
    )  # fmt: skip
    os.close(side)
    seen, deadline, sent = b"", monotonic() + 60, False
    while monotonic() < deadline:
        if not select.select([screen], [], [], 1)[0]:
            continue
        try:
            chunk = os.read(screen, 4096)
        except OSError:
            break
        if not chunk:
            break
        seen += chunk
        if not sent and after in seen:
            os.write(screen, answer.encode() + b"\n")
            sent = True
    os.close(screen)
    return process.wait(10), seen.decode()


def stored(hostbox, name):
    (path,) = hostbox.home.rglob("hostbox.sqlite3")
    with Store(path).transaction() as tx:
        return tx.secret(name)


def test_set_reads_stdin_and_ls_shows_names_hosts_and_versions_only(hostbox):
    made = put(hostbox, "KEY", *HOST, "--host", "x.example", value=f"{VALUE}\n")
    assert (made.returncode, made.stdout) == (0, "KEY stored, version 1\n"), made
    listed = hostbox("secrets", "ls")
    assert listed.stdout.split() == [
        "NAME", "HOSTS", "VERSION", "KEY", "api.anthropic.com,x.example", "1",
    ]  # fmt: skip
    as_json = hostbox("secrets", "ls", "--json")
    assert '"version": 1' in as_json.stdout and "Authorization" not in as_json.stdout
    again = put(hostbox, "--json", "KEY", *HOST, "--format", "{value}x")
    assert again.returncode == 0 and '"version": 2' in again.stdout
    for said in (made, listed, as_json, again):
        assert VALUE not in said.stdout + said.stderr
    assert stored(hostbox, "KEY").value == VALUE


def test_set_on_a_terminal_reads_a_hidden_prompt(hostbox):
    code, screen = typed(hostbox, ["secrets", "set", "KEY", *HOST], VALUE, b"shown")
    assert code == 0, screen
    assert "KEY stored, version 1" in screen and VALUE not in screen
    assert stored(hostbox, "KEY").value == VALUE


def test_rm_asks_first(hostbox):
    assert put(hostbox, "KEY", *HOST).returncode == 0
    assert hostbox("secrets", "rm", "KEY").returncode == 2
    code, screen = typed(hostbox, ["secrets", "rm", "KEY"], "n", b"[y/N]")
    assert code == 1 and "Nothing was deleted" in screen, screen
    assert stored(hostbox, "KEY") is not None
    code, screen = typed(hostbox, ["secrets", "rm", "KEY"], "y", b"[y/N]")
    assert code == 0 and "KEY deleted" in screen, screen
    assert stored(hostbox, "KEY") is None
    assert "not_found" in hostbox("secrets", "rm", "KEY", "--yes").stderr


def test_a_refused_value_is_never_echoed(hostbox):
    wild = put(hostbox, "KEY", "--host", "*.anthropic.com")
    broken = put(hostbox, "KEY", *HOST, value=f"{VALUE}\r\nX-Evil: 1")
    as_json = put(hostbox, "--json", "KEY", *HOST, value=f"{VALUE}\0")
    for said in (wild, broken, as_json):
        assert said.returncode == 2 and "bad_request" in said.stdout + said.stderr
        assert VALUE not in said.stdout + said.stderr
    assert stored(hostbox, "KEY") is None


def test_every_command_hostbox_tells_someone_to_run_exists():
    (verbs,) = [a for a in build()._actions if a.choices]
    told = re.compile(
        r"\b(?:[Rr]uns?|with|[Tt]ry|[Uu]se) `?hostbox ([a-z]+)(?: ([a-z][a-z-]*))?"
    )
    for path in (Path(__file__).parents[2] / "hostbox").rglob("*.py"):
        for first, second in told.findall(path.read_text()):
            assert first in verbs.choices, f"{path}: hostbox {first}"
            group = [
                a for a in verbs.choices[first]._actions if isinstance(a.choices, dict)
            ]
            if group:
                assert second in group[0].choices, f"{path}: hostbox {first} {second}"
