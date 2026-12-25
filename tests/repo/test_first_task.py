import json
import os
import shlex
import subprocess
import sys

from repo_docs import ROOT

TARBALL = "/tmp/r/hostbox-0.1.9-linux-arm64.tar.gz"
STAND_IN = ROOT / "tests/repo/first_task_stand_in.py"
SCRIPT = ROOT / "scripts/first-task.py"
STAGES = ("install", "connect", "mcp", "task")


def run(tmp_path, *more, fail=""):
    (bin := tmp_path / "test tools").mkdir(parents=True)
    for name in "hostbox", "ssh":
        command = shlex.join([sys.executable, str(STAND_IN), name])
        stand_in = f'exec {command} "$@"'
        (bin / name).write_text(f"#!/bin/sh\n{stand_in}\n")
        (bin / name).chmod(0o755)
    log, out = tmp_path / "log", tmp_path / "runs.jsonl"
    env = os.environ | {"PATH": f"{bin}:{os.environ['PATH']}", "STAND_IN_LOG": str(log)}
    env, argv = env | {"STAND_IN_FAIL": fail}, [sys.executable, SCRIPT, *more]
    argv += ["--out", out, "me@host.example", TARBALL]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60)
    calls, lines = log.read_text().splitlines(), out.read_text().splitlines()
    assert lines == [done.stdout.strip()]
    deleted = [json.loads(c[19:])["machine"] for c in calls if "mcp delete_mach" in c]
    nonce = next((c.split()[3] for c in calls if "hostbox token create" in c), None)
    revoked = [c.split()[-1] for c in calls if c.startswith("ssh ") and "revoke" in c]
    assert revoked == (["paired-new", nonce] if nonce else [])
    return done, calls, json.loads(lines[0]), deleted


def test_a_run_times_each_stage_and_writes_one_line(tmp_path):
    (tmp_path / "ssh.config").write_text("Host *\n")
    config = ["--ssh-config", str(tmp_path / "ssh.config")]
    done, calls, line, deleted = run(tmp_path, *config, "--runtime", "docker")
    assert done.returncode == 0 and "failed" not in line, done.stderr
    for stage in "install", "connect", "mcp", "task", "desktopBuild", "desktop":
        assert isinstance(line[stage], float) and line[stage] >= 0
    first = line["install"] + line["connect"] + line["mcp"]
    assert line["total"] == round(first + line["task"], 2)
    desktop = first + line["desktopBuild"] + line["desktop"]
    assert line["desktopTotal"] == round(desktop, 2)
    sshes = [c for c in calls if c.startswith("ssh ")]
    assert sshes and all(c.startswith(f"ssh -F {config[1]} -o") for c in sshes)
    install = next(c for c in calls if "install.sh" in c)
    assert f"host.example sudo sh /tmp/r/install.sh --from {TARBALL} --yes" in install
    assert install.endswith("--runtime docker")
    assert any(c.endswith("sudo hostbox template build desktop") for c in calls)
    assert "hostbox connect ssh://me@host.example --name first-task" in calls
    made = [json.loads(c[19:]) for c in calls if c.startswith("mcp create_machine ")]
    assert [m.get("templateId") for m in made] == [None, "desktop"]
    ran = [json.loads(c[9:])["machine"] for c in calls if c.startswith("mcp exec ")]
    assert ran == [f"m-{m['name']}" for m in made] == deleted


def test_a_failed_stage_is_named_cleaned_up_and_recorded_with_no_secret(tmp_path):
    for fail, stage, error in [
        ("install", "install", "ssh exited 255"),
        ("exec", "task", "exec: x"),
        ("read", "task", "read_file read other content than exec wrote"),
        ("desktop_start", "desktop", "desktop_start: x"),
        ("build", "desktopBuild", "ssh exited 1"),
        ("start_failed", "task", "create_machine: start_failed"),
        ("die", "task", "hostbox mcp ended before it answered tools/call"),
    ]:
        done, calls, got, deleted = run(tmp_path / fail, fail=fail)
        assert done.returncode == 1 and (got["failed"], got["error"]) == (stage, error)
        assert not {"desktopTotal", "left"} & set(got), got
        done = stage in ("desktopBuild", "desktop")  # the first task was done before
        first = done and round(sum(got[s] for s in STAGES[:4]), 2)
        assert got.get("total") == (first if done else None)
        made = [f"m-{json.loads(c[19:])['name']}" for c in calls if "create_mach" in c]
        assert deleted == (["m-made"] if fail == "start_failed" else made)
        for said in "me@", "host.example", "hba_", "ssh -", "install.sh":
            assert said not in json.dumps(got), got


def test_missing_ssh_records_the_install_failure(tmp_path):
    config = tmp_path / "ssh.config"
    config.write_text("Host *\n")
    out = tmp_path / "runs.jsonl"
    done = subprocess.run(
        [sys.executable, SCRIPT, "--ssh-config", config, "--out", out,
         "me@host.example", TARBALL],
        env=os.environ | {"PATH": str(tmp_path)},
        capture_output=True, text=True, timeout=10,
    )
    assert done.returncode == 1
    assert out.read_text().splitlines() == [done.stdout.strip()]
    got = json.loads(done.stdout)
    assert got["failed"] == "install"
    assert got["error"] == "ssh is required with --ssh-config"
    assert "Traceback" not in done.stderr
