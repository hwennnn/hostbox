"""Run the package quickstart with a stand-in CLI that cannot contact a host."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from repo_docs import ROOT

EXAMPLE = (ROOT / "PACKAGE.md").read_text().split("## Try it with no host")[1]
SCRIPT = EXAMPLE.split("```sh\n")[1].split("```")[0]
REMOTE = "https://remote.example.test"
STUB = """
import fcntl, json, os, signal, sys
from pathlib import Path

here = Path(__file__).parent
if here.name == "bin":
    here = here.parents[1]
case = (here / "case").read_text()
cmd = sys.argv[1]
with (here / "calls").open("a") as log:
    env = {k: v for k, v in os.environ.items() if k.startswith(("HOSTBOX_", "HOME"))}
    print(json.dumps([sys.argv[1:], env]), file=log)
if cmd == "up":
    if case == "startup" or "--detach" in sys.argv:
        sys.exit(1)
    signal.alarm(10)
    url = "https://remote.example.test" if case == "remote" else "http://127.0.0.1:43210"
    run = Path(os.environ["HOSTBOX_RUN_DIR"])
    (here / "pid").write_text(str(os.getpid()))
    lock = (run / "hostboxd.pid").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    lock.write(str(os.getpid()))
    lock.flush()
    info = run.stat()
    pid = 1 if case == "stale" else os.getpid()
    if case == "port":
        url = "http://127.0.0.1:65536"
    stamp = f"{info.st_dev} {info.st_ino} {pid} {url}"
    (run / "hostboxd.identity").write_text(stamp)
    (run / "hostboxd.url").write_text(url)
    print(f"hostboxd running on {url}", flush=True)
    if case in ("normal", "bad-exit", "lost-wait"):
        import time
        while not (run / "shutdown").exists():
            time.sleep(0.02)
        sys.exit(5 if case == "bad-exit" else 0)
    signal.pause()
elif cmd == "down":
    assert sys.argv[2:] == ["--keep"]
    if case == "refuse-stop":
        sys.exit(1)
    (Path(os.environ["HOSTBOX_RUN_DIR"]) / "shutdown").touch()
elif cmd == "status":
    kind = "docker" if case == "wrong-runtime" else "fake"
    print(json.dumps({"host": {"runtime": {"kind": kind}}}))
elif cmd == "create":
    if case == "create":
        sys.exit(1)
    print(json.dumps({"id": "m_fixture"}))
elif cmd == "exec":
    print("hello")
else:
    sys.exit(1)
"""


@pytest.mark.parametrize(
    "case, expected",
    [
        ("startup", ["up"]),
        ("remote", ["up"]),
        ("port", ["up"]),
        ("stale", ["up"]),
        ("redirect", ["up"]),
        ("timeout", ["up"]),
        ("wrong-runtime", ["up", "status"]),
        ("create", ["up", "status", "create"]),
        ("success", ["up", "status", "create", "exec"]),
    ],
)
def test_package_example_stays_on_its_own_fake_host(tmp_path, case, expected):
    hosts = tmp_path / ".hostbox/hosts"
    hosts.mkdir(parents=True)
    (hosts / ".default").write_text("remote")
    saved = hosts / "remote.toml"
    record = f'address = "{REMOTE}"\ntoken = "hba_fixture"\n'
    saved.write_text(record)
    (tmp_path / "case").write_text(case)
    (tmp_path / "python3").symlink_to(sys.executable)
    stub = tmp_path / "hostbox"
    stub.write_text(f"#!{sys.executable}\n{STUB}")
    stub.chmod(0o700)
    paths = ("HOME", "HOSTBOX_CONFIG_DIR", "HOSTBOX_DATA_DIR", "HOSTBOX_RUN_DIR")
    env = dict.fromkeys(paths, str(tmp_path)) | {
        "PATH": str(tmp_path), "TMPDIR": str(tmp_path), "HOSTBOX_HOST": "remote",
        "HOSTBOX_URL": REMOTE, "HOSTBOX_TOKEN": "fixture", "HOSTBOX_PORT": "43211",
    }
    script = SCRIPT.replace("import json", probe(tmp_path) + "\nimport json")
    result = subprocess.run(
        ["/bin/sh", "-c", script], env=env, cwd=tmp_path, timeout=15,
        capture_output=True, text=True,
    )
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert [args[0] for args, _ in calls] == expected
    assert (result.returncode == 0) == (case == "success")
    assert calls[0][0] == ["up", "--runtime", "fake"]
    initial = calls[0][1]
    assert initial["HOSTBOX_PORT"] == "0"
    assert not {"HOSTBOX_HOST", "HOSTBOX_TOKEN", "HOSTBOX_URL"} & initial.keys()
    assert len({initial[key] for key in paths}) == 1
    for key in paths:
        path = Path(initial[key])
        assert path.is_relative_to(tmp_path) and not path.exists()
    for _, current in calls[1:]:
        assert current == initial | {"HOSTBOX_URL": "http://127.0.0.1:43210"}
    if case == "success":
        assert calls[-1][0] == ["exec", "m_fixture", "--", "echo", "hello"]
    assert saved.read_text() == record
    check_probe(tmp_path, case)


def probe(path):
    """Replace HTTP before the example runs. No listener or network is needed."""
    return f"from pathlib import Path\nhere = Path({str(path)!r})\n" + """
import http.client, signal, time
case = (here / "case").read_text()
alarm = signal.alarm
signal.alarm = lambda seconds: alarm(min(2, seconds))
attempts = 0

class Probe:
    def __init__(self, host, port, timeout):
        assert (host, port) == ("127.0.0.1", 43210)
        assert 0 < timeout <= 1

    def request(self, method, path):
        global attempts
        assert (method, path) == ("GET", "/healthz")
        attempts += 1
        (here / "attempts").write_text(str(attempts))
        if case == "timeout":
            time.sleep(8)
        if attempts == 1:
            raise ConnectionRefusedError

    def getresponse(self):
        self.status = 302 if case == "redirect" else 200
        return self

    def read(self, limit):
        state = ["starting", "degraded", "ok"][attempts - 2]
        return json.dumps({"service": "hostboxd", "status": state}).encode()

    def close(self):
        pass

http.client.HTTPConnection = Probe
"""


def check_probe(path, case):
    if case != "startup":
        with pytest.raises(ProcessLookupError):
            os.kill(int((path / "pid").read_text()), 0)
    attempts = path / "attempts"
    if case in ("startup", "port", "stale", "remote"):
        assert not attempts.exists()
    else:
        count = {"redirect": 2, "timeout": 1}.get(case, 4)
        assert int(attempts.read_text()) == count


@pytest.mark.parametrize("case", [
    "success", "redirect", "timeout", "stale", "startup", "normal",
    "refuse-stop", "bad-exit", "wrong-lock", "still-live", "lost-wait",
])
def test_lab_waits_for_health_and_reaps_failed_child(tmp_path, case):
    (tmp_path / "case").write_text(case)
    entry = tmp_path / ".venv/bin"
    entry.mkdir(parents=True)
    cli = entry / "hostbox"
    cli.write_text(f"#!{sys.executable}\n" + STUB)
    cli.chmod(0o700)
    python = entry / "python"
    python.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(ROOT)!r})\n"
        + probe(tmp_path)
        + "\nexec(sys.stdin.read() if sys.argv.pop(1) == '-' else sys.argv.pop(1))\n"
    )
    python.chmod(0o700)
    script = """
source "$1" || exit 1
echo http://127.0.0.1:12345 > "$LAB_DIR/hostboxd.url"
mkdir "$LAB_DIR/jobs" || exit 2
if lab-start; then
    test "$LAB" = http://127.0.0.1:43210 || exit 3
    case "$2" in
        normal) lab-finish && test ! -e "$LAB_DIR" || exit 4 ;;
        success) lab-crash || exit 5 ;;
        bad-exit) lab-finish && exit 6 ;;
        lost-wait)
            wait() { builtin wait "$1"; return 127; }
            lab-finish && exit 14 ;;
        wrong-lock|refuse-stop|still-live)
            if test "$2" = wrong-lock; then
                echo 1 > "$LAB_DIR/hostboxd.pid"
                lab-crash && exit 7
            fi
            lab-finish && exit 8
            test -s "$LAB_DIR/log" && kill -0 "$lab_pid" || exit 9
            printf %s "$lab_pid" > "$LAB_DIR/hostboxd.pid"
            lab-crash || exit 10 ;;
        *) exit 11 ;;
    esac
else
    case "$2" in redirect|timeout|stale|startup) ;; *) exit 12 ;; esac
fi
if [[ $2 = bad-exit || $2 = lost-wait ]]; then
    test -n "$lab_pid" && test -s "$LAB_DIR/log"
else
    [[ -z $lab_pid && -z $LAB ]] || exit 13
    [[ "$2" = normal || -f $LAB_DIR/log ]]
fi
"""
    subprocess.run(
        ["/bin/bash", "-c", script, "bash", ROOT / "docs/guide/lab.bash", case],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path)},
        timeout=12, check=True,
    )
    check_probe(tmp_path, case)


@pytest.mark.parametrize(
    "case, expected",
    [
        ("refused", ["connect"]),
        ("wrong-address", ["connect"]),
        ("invalid-name", ["connect"]),
        ("broken-json", ["connect"]),
        ("changed", ["connect", "hosts"]),
        ("run-failed", ["connect", "hosts", "run"]),
        ("ok", ["connect", "hosts", "run"]),
    ],
)
def test_package_ssh_uses_only_the_confirmed_entry(tmp_path, case, expected):
    from hostbox.cli.parser import build

    script = EXAMPLE.split("## Use a real host")[1].split("```sh\n")[1].split("```")[0]
    owner = tmp_path / ".hostbox/hosts/trial.toml"
    owner.parent.mkdir(parents=True)
    owner.write_text('install_id = "same"\nowner = "old-owner"\n')
    marker = owner.parent / ".default"
    marker.write_text("trial")
    original = owner.read_bytes()
    (tmp_path / "python3").symlink_to(sys.executable)
    cli = tmp_path / "hostbox"
    cli.write_text(f"#!{sys.executable}\n" + r"""
import json, os, sys

args = sys.argv[1:]
with open("calls", "a") as log:
    print(json.dumps(args), file=log)
assert not any(key.startswith("HOSTBOX_") for key in os.environ)
case = os.environ["CASE"]
profile = os.environ["HOME"]
assert os.path.dirname(profile) == os.getcwd()
assert os.stat(profile).st_mode & 0o077 == 0
with open("profiles", "a") as f:
    print(profile, file=f)
entry = {"name": "trial", "address": "ssh://you@your-server"}
if args[0] == "connect":
    assert args == ["connect", entry["address"], "--name", "trial", "--json"]
    assert not os.path.lexists(os.path.join(profile, ".hostbox"))
    if case == "refused":
        sys.exit(1)
    if case == "wrong-address":
        entry["address"] = "ssh://other@other.example"
    if case == "invalid-name":
        entry["name"] = "."
    print("private-fixture" if case == "broken-json" else json.dumps(entry))
elif args[0] == "hosts":
    assert args == ["hosts", "ls", "--json"]
    if case == "changed":
        entry["address"] = "ssh://other@other.example"
    old = {"name": "lab", "address": "ssh://other@other.example", "default": True}
    print(json.dumps({"hosts": [old, entry]}))
else:
    assert args == ["run", "--host", "trial", "--", "echo", "hello"]
    sys.exit(125 if case == "run-failed" else 0)
""")
    cli.chmod(0o700)
    env = dict(PATH=str(tmp_path), HOME=str(tmp_path), CASE=case)
    for key in ("HOST", "URL", "TOKEN", "CONFIG_DIR", "DATA_DIR", "RUN_DIR", "PORT"):
        env["HOSTBOX_" + key] = "private-fixture"
    result = subprocess.run(
        ["/bin/sh", "-c", script], cwd=tmp_path, env=env, timeout=10,
        capture_output=True, text=True,
    )
    assert owner.read_bytes() == original and marker.read_text() == "trial"
    profiles = (tmp_path / "profiles").read_text().splitlines()
    assert len(set(profiles)) == 1 and profiles[0] in result.stdout
    assert "private-fixture" not in result.stdout + result.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert [args[0] for args in calls] == expected
    assert (result.returncode == 0) == (case == "ok")
    for args in calls:
        build(args).parse_args(args)
