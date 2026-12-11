import asyncio
import json
import os
import subprocess
import sys
from itertools import count
from pathlib import Path
from unittest.mock import patch

import pytest

from hostbox.bench import run as bench_run
from hostbox.bench.report import Sample
from hostbox.bench.run import CannotMeasure, bursts, compared, linux_facts, measure
from hostbox.bench.sides import Hostbox, WrongWork, held_by, runtime_view
from hostbox.cli.bench import said
from hostbox.cli.parser import build

QUICK = ["--runs", "2", "--samples", "3"]
ROOT = Path(__file__).parents[2]


LATE_ANSWER = """
import asyncio, time
from hostbox.client.client import Client
from hostbox.runtime.fake import FakeRuntime

create, ensure_disk = Client.create, FakeRuntime.ensure_disk

def late(self, *args, **kwargs):
    answer = create(self, *args, **kwargs)
    time.sleep(0.2)
    return answer

async def slow(self, *args, **kwargs):
    await asyncio.sleep(0.05)
    return await ensure_disk(self, *args, **kwargs)

Client.create, FakeRuntime.ensure_disk = late, slow
"""


def bench(tmp_path, *argv, **env_too):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
    env |= {"HOME": str(tmp_path)} | env_too
    return subprocess.run(
        [sys.executable, "-m", "hostbox", "bench", *argv], env=env, text=True,
        capture_output=True, timeout=120,
    )  # fmt: skip


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_fake_writes_one_line_a_run_with_every_field_the_spec_lists(tmp_path):
    """Each create's disk is slow and its answer reaches the bench late, as on a
    busy host, so its steps begin inside `accept`."""
    (tmp_path / "late").mkdir()
    (tmp_path / "late/sitecustomize.py").write_text(LATE_ANSWER)
    out = tmp_path / "runs.jsonl"
    late = {"PYTHONPATH": str(tmp_path / "late")}
    done = bench(tmp_path, "fake", *QUICK, "--out", str(out), **late)
    assert done.returncode == 0, done.stderr
    first, second = lines(out)
    assert len(first["samples"]) == first["sample_count"] == 3
    assert first["status"] == second["status"] == "ok"
    assert first["error_count"] == 0
    assert first["work_check"]["nonces_matched"] == 3
    assert first["runtime"]["kind"] == "fake"
    assert first["percentiles"]["p50"] > 0
    assert first["template_digest"] == "sha256:fake"
    for field in ("cpu_model", "cpus", "memory_bytes", "kernel", "virtual"):
        assert field in first["host"]
    assert len(first["load_before"]) == len(first["load_after"]) == 3
    assert first["commit"]
    assert first["settings"]["pool"]["maxInstances"] == 4
    assert "percentiles p50 over 2 runs" in done.stdout
    for sample in first["samples"]:
        assert set(sample["steps"]) == {"disk", "launch", "rest"}
        assert sample["steps"]["disk"] >= 50
        spans = sample["phases"]["accept"] + sample["phases"]["converge"]
        assert sum(sample["steps"].values()) == pytest.approx(spans, abs=0.01)
    assert set(first["steps"]) == {"disk", "launch", "rest"}


def test_exec_and_start_exec_and_burst_on_fake(tmp_path):
    for scenario in ("exec", "start-exec"):
        out = tmp_path / f"{scenario}.jsonl"
        argv = (scenario, "--runtime", "fake", *QUICK, "--out", str(out))
        done = bench(tmp_path, *argv)
        assert done.returncode == 0, done.stdout + done.stderr
        assert lines(out)[0]["status"] == "ok"
    out = tmp_path / "burst.jsonl"
    argv = ("burst", "--runtime", "fake", "--runs", "2", "--out", str(out))
    done = bench(tmp_path, *argv)
    assert done.returncode == 0, done.stdout + done.stderr
    runs = lines(out)
    assert [run["settings"]["n"] for run in runs] == [1, 2, 4, 8, 16, 32] * 2
    assert all(run["rate_per_second"] > 0 for run in runs)
    assert [run["settings"]["samples"] for run in runs[:6]] == [1, 2, 4, 8, 16, 32]


def test_resume_times_from_the_resume_to_the_first_exec_on_fake(tmp_path):
    out = tmp_path / "resume.jsonl"
    done = bench(tmp_path, "resume", "--runtime", "fake", *QUICK, "--out", str(out))
    assert done.returncode == 0, done.stdout + done.stderr
    first = lines(out)[0]
    assert first["status"] == "ok"
    assert first["image_bytes"] == 512 * 2**20
    assert "image 512 MiB" in done.stdout
    names = {"suspend", "accept", "converge", "exec", "second_exec"}
    assert set(first["phases"]["hostbox"]) == names
    for sample in first["samples"]:
        timed = sample["phases"]["accept"] + sample["phases"]["converge"]
        assert sample["ms"] == pytest.approx(timed + sample["phases"]["exec"], abs=0.1)
        assert sample["image_bytes"] == 512 * 2**20
        assert set(sample["steps"]) == {"launch", "rest"}
    assert set(first["steps"]) == {"launch", "rest"}


def test_resume_is_refused_where_the_runtime_cannot_suspend():
    class Docker:
        def host(self):
            return {"runtime": {"kind": "docker"}, "installId": "i",
                    "capabilities": {"suspend": False}}  # fmt: skip

    with pytest.raises(CannotMeasure, match="resume needs a runtime that can suspend"):
        list(measure(Docker(), "resume", 1, 1, None))


def test_raw_on_fake_is_refused(tmp_path):
    done = bench(tmp_path, "raw", "--runtime", "fake", *QUICK)
    assert done.returncode == 1
    assert "raw needs the docker runtime" in done.stderr


def test_a_guest_says_it_is_one_where_cpuinfo_does_not():
    arm = "processor\t: 0\nBogoMIPS\t: 48.00\nFeatures\t: fp asimd\n"
    assert linux_facts(arm, "apple")[1] is True
    assert linux_facts(arm, "")[1] is False
    assert linux_facts("flags : fpu hypervisor vmx\n", "")[1] is True
    assert linux_facts("model name\t: Xeon\n", "") == ("Xeon", False)


def test_a_run_says_what_a_commit_costs_on_this_disk(tmp_path):
    out = tmp_path / "runs.jsonl"
    done = bench(tmp_path, "fake", *QUICK, "--out", str(out))
    assert done.returncode == 0, done.stderr
    assert lines(out)[0]["commit_ms"]["p50"] > 0


def test_a_config_sizes_the_pool_of_bench_s_own_hostboxd(tmp_path):
    config, out = tmp_path / "pool.toml", tmp_path / "runs.jsonl"
    config.write_text("[pool]\nmax_instances = 7\n")
    argv = ("exec", "--runtime", "fake", *QUICK, "--out", str(out))
    done = bench(tmp_path, *argv, "--config", str(config))
    assert done.returncode == 0, done.stderr
    assert lines(out)[0]["settings"]["pool"]["maxInstances"] == 7


def test_the_bench_flags_are_there():
    args = build().parse_args(["bench", "exec", "--config", "c"])
    assert str(args.config) == "c"


def wrong_nonce_on_call(monkeypatch, number):
    real, calls = Hostbox.run, count()

    def run(self, machine, nonce):
        if next(calls) == number:
            raise WrongWork("planted wrong nonce")
        return real(self, machine, nonce)

    monkeypatch.setattr(Hostbox, "run", run)


def left_behind_on_call(monkeypatch, number):
    real, calls = Hostbox.left, count()

    def left(self, machine):
        return 1 if next(calls) == number else real(self, machine)

    monkeypatch.setattr(Hostbox, "left", left)


@pytest.mark.parametrize("scenario", ["exec", "start-exec"])
def test_a_machine_a_run_leaves_behind_voids_that_run(monkeypatch, scenario):
    left_behind_on_call(monkeypatch, 2)
    first, second = measure(None, scenario, 2, 2, "fake")
    assert first["status"] == "errors"
    assert first["percentiles"] is None
    assert first["error_count"] == first["work_check"]["wrong"] == 1
    assert "the runtime still holds 1 of" in first["samples"][-1]["error"]
    assert second["status"] == "ok"


def test_a_machine_the_first_look_leaves_behind_voids_every_run(monkeypatch):
    left_behind_on_call(monkeypatch, 0)
    runs = list(measure(None, "exec", 2, 2, "fake"))
    assert [run["status"] for run in runs] == ["errors", "errors"]
    assert {run["samples"][0]["error"].split(" of ")[0] for run in runs} == {
        "WrongWork: the runtime still holds 1"
    }


def test_a_leak_in_a_round_makes_a_comparison_inconclusive(monkeypatch):
    monkeypatch.chdir(ROOT)
    left_behind_on_call(monkeypatch, 2)
    found = compared(ROOT, "fake", "exec", 2, 2)
    assert found["verdict"] == "inconclusive"
    assert (found["base_errors"], found["head_errors"]) == (1, 0)


def test_a_burst_with_an_error_reports_no_rate(monkeypatch):
    wrong_nonce_on_call(monkeypatch, 1)
    failed, clean, *_ = measure(None, "burst", 1, 1, "fake")
    assert failed["status"] == "errors"
    assert failed["rate_per_second"] is None
    assert "/s" not in said(failed)
    assert clean["rate_per_second"] > 0
    assert f"{clean['rate_per_second']}/s" in said(clean)


def test_an_error_on_either_side_of_a_burst_voids_both_rates(monkeypatch):
    wrong = [Sample("raw", None, {}, "engine refused")]
    monkeypatch.setattr(bench_run, "raw_burst", lambda machine, n: (wrong, 7.0))
    monkeypatch.setattr(bench_run, "burst", lambda sides: ([], 9.0))
    context = {"host": {"cpus": 1}, "settings": {}}
    for run in bursts(None, None, "docker", context, []):
        assert run["rate_per_second"] is None
        assert run["raw_rate_per_second"] is None


def test_a_failed_warmup_invalidates_every_run(monkeypatch):
    wrong_nonce_on_call(monkeypatch, 0)
    runs = list(measure(None, "exec", 2, 2, "fake"))
    assert len(runs) == 2
    for run in runs:
        assert run["status"] == "errors"
        assert run["percentiles"] is None
        assert run["error_count"] == run["work_check"]["wrong"] == 1
        assert run["sample_count"] == 3
        warmup = run["samples"][0]
        assert warmup["error"] == "warmup: WrongWork: planted wrong nonce"
        assert warmup["ms"] is None
        assert warmup["phases"] == {}


def test_a_failed_warmup_invalidates_every_burst(monkeypatch):
    wrong_nonce_on_call(monkeypatch, 0)
    runs = list(measure(None, "burst", 1, 1, "fake"))
    assert [run["settings"]["n"] for run in runs] == [1, 2, 4, 8, 16, 32]
    assert {run["status"] for run in runs} == {"errors"}
    assert {run["error_count"] for run in runs} == {1}
    assert {run["rate_per_second"] for run in runs} == {None}


@pytest.mark.parametrize(
    ("call", "failed", "clean"),
    [(0, "base_errors", "head_errors"), (1, "head_errors", "base_errors")],
)
def test_a_failed_warmup_makes_a_comparison_inconclusive(
    monkeypatch, call, failed, clean
):
    monkeypatch.chdir(ROOT)
    wrong_nonce_on_call(monkeypatch, call)
    found = compared(ROOT, "fake", "exec", 2, 2)
    assert found["verdict"] == "inconclusive"
    assert (found[failed], found[clean]) == (1, 0)
    assert found["base_rounds"] == found["head_rounds"] == []


@pytest.mark.parametrize("flag", ["--samples", "--runs", "--rounds"])
@pytest.mark.parametrize("value", ["0", "-1", "two"])
def test_a_count_must_be_above_zero(capsys, flag, value):
    with pytest.raises(SystemExit) as refused:
        build().parse_args(["bench", "exec", flag, value])
    assert refused.value.code == 2
    assert f"{value!r} is not a whole number above 0" in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["samples", "runs", "rounds"])
def test_a_count_of_one_is_enough(flag):
    args = build().parse_args(["bench", "exec", f"--{flag}", "1"])
    assert getattr(args, flag) == 1


def test_a_firecracker_machine_is_held_by_its_record_and_its_disk(tmp_path):
    install = tmp_path / "installs" / "ours"
    (install / "instances").mkdir(parents=True)
    (install / "disks").mkdir()
    record = {"instance_id": "i-a", "machine_id": "m-a"}
    (install / "instances" / "i-a.json").write_text(json.dumps(record))
    (install / "disks" / "m-a.ext4").write_bytes(b"")
    view = runtime_view("firecracker", "ours", tmp_path)
    assert asyncio.run(held_by(view(), "m-a")) == 2
    assert asyncio.run(held_by(view(), "m-b")) == 0
    (install / "instances" / "i-b.json").write_text("{}")
    read = Path.read_bytes  # i-b's runtime removes it between the listing and the read
    gone = lambda path: (path.stem == "i-b" and path.unlink(), read(path))[1]  # noqa: E731
    with patch.object(Path, "read_bytes", gone):
        assert asyncio.run(held_by(view(), "m-a")) == 2


def test_a_firecracker_memory_image_is_the_blocks_its_files_hold(tmp_path):
    image = tmp_path / "installs" / "ours" / "images" / "m-a"
    image.mkdir(parents=True)
    (image / "mem").write_bytes(b"x" * 300)
    (image / "state").write_bytes(b"x" * 20)
    (image.parent / ".m-b").mkdir()
    listed = asyncio.run(runtime_view("firecracker", "ours", tmp_path)().list_images())
    held = sum(f.stat().st_blocks * 512 for f in image.iterdir())
    assert [(i.machine_id, i.size_bytes) for i in listed] == [("m-a", held)]
