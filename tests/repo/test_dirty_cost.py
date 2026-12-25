"""dirty-cost.sh changes only what it made, and puts back the dirty values it found."""

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/dirty-cost.sh"
# A shell cannot trap a signal ignored when it started, as in a background job.
SIGNALS = (signal.SIGINT, signal.SIGTERM)
# One stand-in for sudo, docker, the writer, and sysctl with Linux's pairing:
# writing one of a pair zeroes the other only when the value changes.
STUB = r"""
import json, os, sys
from pathlib import Path
name, args, state = Path(sys.argv[0]).name, sys.argv[1:], Path(os.environ["STUB"])
said = " ".join(args)
if name == "sudo":
    os.execvp(args[0], args)
if name == "python3":
    if "os.fsync" not in args[-2]:
        os.execv(sys.executable, [sys.executable, *args])
    print('"mib_s": 300.0, "longest_write_ms": 9.0, "longest_fsync_ms": 9.0')
    sys.exit()
with open(state / "calls", "a") as calls:
    print(name, said, file=calls)
values = json.loads((state / "values").read_text())
other = {"bytes": "ratio", "ratio": "bytes"}
if name == "sysctl" and args[0] == "-n":
    print("\n".join(str(values[k]) for k in args[1:]))
elif name == "sysctl":
    for key, value in (a.split("=") for a in args if a.startswith("vm.dirty")):
        if values[key] != int(value):
            values[key], kind = int(value), key.rsplit("_", 1)[1]
            values[key.replace(kind, other[kind])] = 0
    (state / "values").write_text(json.dumps(values))
    if "vm.dirty_bytes=67108864" in args and os.environ.get("STUB_SIGNAL"):
        os.kill(os.getppid(), int(os.environ["STUB_SIGNAL"]))
elif name == "hostbox":
    print("other running" if args[0] == "jobs" else 0)
elif os.environ.get("STUB_FAIL", "\0") in said:
    sys.exit(42)
elif args[0] in ("container", "volume") and args[1] == "inspect":
    there = os.environ.get("STUB_" + args[0].upper(), "")
    if not there:
        sys.exit(1)
    if "-f" in args:
        running = "true " if "Running" in args[3] else ""
        print(running + ("1" if there == "mine" else ""))
elif "-T 60" in said:
    print(os.environ.get("STUB_TPS", "tps = 12843.5 (without initial connection time)"))
elif args[-1] == "cat /tmp/pgl*":
    print("0 1 900 0 0 0\n" * int(os.environ.get("STUB_LOG", "100")), end="")
"""
NORMAL = {"vm.dirty_bytes": 0, "vm.dirty_background_bytes": 0,
          "vm.dirty_ratio": 20, "vm.dirty_background_ratio": 10}  # fmt: skip
MIXED = [
    NORMAL | {"vm.dirty_background_bytes": 8 << 20, "vm.dirty_background_ratio": 0},
    NORMAL | {"vm.dirty_bytes": 128 << 20, "vm.dirty_ratio": 0},
]
NEITHER, BOTH = NORMAL | {"vm.dirty_ratio": 0}, NORMAL | {"vm.dirty_bytes": 1 << 26}


def dirty_cost(tmp_path, step, values=NORMAL, container="mine", **stub):
    (bin := tmp_path / "bin").mkdir(parents=True)
    (bin / "stub").write_text(f"#!{sys.executable}\n{STUB}")
    (bin / "stub").chmod(0o755)
    for name in ("sudo", "sysctl", "docker", "python3", "hostbox"):
        (bin / name).symlink_to("stub")
    (tmp_path / "values").write_text(json.dumps(values))
    (tmp_path / "data").mkdir(exist_ok=True)
    env = os.environ | {"STUB_CONTAINER": container} | stub
    env |= {"PATH": f"{bin}:{os.environ['PATH']}", "STUB": str(tmp_path)}
    env["DIR"] = str(tmp_path / "data")
    run = ["bash", str(SCRIPT), *step.split()]
    done = subprocess.run(
        run, capture_output=True, text=True, env=env, timeout=60,
        preexec_fn=lambda: [signal.signal(n, signal.SIG_DFL) for n in SIGNALS],
    )  # fmt: skip
    calls = (tmp_path / "calls").read_text() if (tmp_path / "calls").exists() else ""
    return done, json.loads((tmp_path / "values").read_text()), calls


@pytest.mark.parametrize("whose", ["theirs", "mine"])
def test_down_removes_only_what_carries_its_label(tmp_path, whose):
    done, _, calls = dirty_cost(tmp_path, "down", NORMAL, whose, STUB_VOLUME=whose)
    assert done.returncode == 0, done.stderr
    removed = [f"{x} dirty-cost-pg" in calls for x in ("docker rm -f", "volume rm")]
    assert removed == [whose == "mine"] * 2, calls
    assert ("leaves the container" in done.stdout) == (whose == "theirs")


@pytest.mark.parametrize("kind", ["", "CONTAINER", "VOLUME"])
def test_up_refuses_a_name_already_there_and_labels_what_it_makes(tmp_path, kind):
    there = {"container": "", f"STUB_{kind}": "theirs"}
    done, _, calls = dirty_cost(tmp_path, "up", **there)
    assert done.returncode == bool(kind) == ("there already" in done.stderr)
    made = [f"{x} --label hostbox.dirty-cost=1" in calls
            for x in ("volume create", "run -d --name dirty-cost-pg")]  # fmt: skip
    assert made == [not kind] * 2, calls


@pytest.mark.parametrize("values", [NEITHER, BOTH])
def test_a_round_refuses_what_it_cannot_put_back_or_measure_on(tmp_path, values):
    for there, case in [("theirs", NORMAL), ("mine", values)]:
        done, after, calls = dirty_cost(tmp_path / there, "round", case, there)
        assert done.returncode == 1 and "changed nothing" in done.stderr, there
        assert " -w " not in calls and after == case


@pytest.mark.parametrize("found", MIXED)
def test_a_round_puts_back_each_pair_by_its_own_kind(tmp_path, found):
    done, values, _ = dirty_cost(tmp_path, "round", found)
    assert done.returncode == 0, done.stderr
    assert values == found
    runs = [json.loads(x) for x in (tmp_path / "data/runs.jsonl").open()]
    assert [r["setting"] + r["workload"][0] for r in runs] == ["Ap", "Bp", "Aw", "Bw"]
    assert runs[0]["tps"] == 12843.5 and runs[0]["p99_ms"] == 0.9


FAILS = [
    {"STUB_SIGNAL": str(signal.SIGINT)}, {"STUB_SIGNAL": str(signal.SIGTERM)},
    {"STUB_FAIL": "-T 60"}, {"STUB_TPS": "tps = nan"}, {"STUB_LOG": "0"},
]  # fmt: skip


@pytest.mark.parametrize("stub", FAILS, ids=lambda x: "=".join(*x.items()))
def test_a_round_that_fails_appends_nothing_and_puts_back(tmp_path, stub):
    done, values, _ = dirty_cost(tmp_path, "round", MIXED[0], **stub)
    assert done.returncode != 0
    assert "appended nothing" in done.stderr, done.stderr
    assert values == MIXED[0]
    assert not (tmp_path / "data/runs.jsonl").exists()


def test_down_leaves_every_file_but_its_own_marker(tmp_path):
    (data := tmp_path / "data").mkdir()
    names = ["round", "runs.jsonl", "said", "written"]
    for name in names:
        (data / name).write_text("theirs")
    done, _, calls = dirty_cost(tmp_path, "down", NORMAL, "theirs")
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in data.iterdir()) == names
    assert "image rm" not in calls and f"stay in {data}" in done.stdout


def test_a_flooded_round_with_no_flood_written_fails_and_appends_nothing(tmp_path):
    done, values, _ = dirty_cost(tmp_path, "round guest")
    assert done.returncode != 0 and "wrote no file" in done.stderr, done
    assert not (tmp_path / "data" / "runs.jsonl").exists() and values == NORMAL
