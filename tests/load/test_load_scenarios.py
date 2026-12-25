import json
import os
import subprocess
import sys

import pytest

from hostbox.bench import load, slo
from hostbox.bench.load import order, verdicts
from hostbox.bench.slo import verdict

QUICK = {
    "spike": ["count=3", "seconds=0.3"],
    "churn": ["minutes=0.05"],
    "queue": ["count=10", "interactive=3"],
    "kill-api": ["kills=2"],
    "lose-instances": ["count=2"],
}
PROVEN = {
    "spike": ["queue_wait_p95_ms"],
    "churn": ["disk_growth_gib"],
    "queue": ["interactive_passed", "batch_out_of_order"],
    "kill-api": ["converge_ms"],
    "lose-instances": ["instance_lost_ms"],
}


@pytest.mark.parametrize("name", QUICK)
def test_make_load_writes_one_run_and_says_a_verdict_per_target(tmp_path, name):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
    env["HOME"] = str(tmp_path)
    done = subprocess.run(
        [sys.executable, "-m", "hostbox.bench.load", name, *QUICK[name],
         f"out={tmp_path}"], env=env, text=True, capture_output=True, timeout=120,
    )  # fmt: skip
    (file,) = tmp_path.glob(f"{name}-fake-*.json")
    run = json.loads(file.read_text())
    assert run["scenario"] == name and run["runtime"]["kind"] == "fake"
    assert {"at", "commit", "host", "pool", "settings", "values", "samples"} <= set(run)
    assert run["samples"] and run["host"]["cpus"]
    values = run["values"]
    assert values["errors"] == values["orphans"] == values["invariant_violations"] == 0
    assert None not in [values[measure] for measure in PROVEN[name]], values
    said = [x for x in done.stdout.splitlines() if x.startswith(f"load: {name} ")]
    said = [x for x in said if not x.endswith("evidence with no target")]
    assert sorted(x.split()[2] for x in said) == sorted(values)
    assert done.returncode == (1 if any(x.endswith(" fail") for x in said) else 0)
    if name == "lose-instances":
        assert run["samples"]["exec"].startswith("running at the kill, then ")


def test_a_run_is_judged_only_against_promoted_runs(monkeypatch, tmp_path):
    runs, fresh = tmp_path / "runs", tmp_path / "fresh"
    runs.mkdir()
    base = {"scenario": "spike", "runtime": {"kind": "fake"}, "values": {}}
    base |= {"at": "2026-11-09T00:00:00+00:00", "values": {"exec_p95_ms": 10}}
    (runs / "spike-fake-base.json").write_text(json.dumps(base))
    monkeypatch.setattr(slo, "RUNS", runs)
    monkeypatch.setattr(slo, "FRESH", fresh, raising=False)
    slow = base | {"values": {"exec_p95_ms": 1000}}
    for second in (1, 2):
        at = f"2026-11-09T00:0{second}:00+00:00"
        monkeypatch.setattr(load, "measure", lambda *_, at=at: slow | {"at": at})
        assert load.main(["spike"]) == 1
    assert [f.name for f in runs.iterdir()] == ["spike-fake-base.json"]
    assert len(list(fresh.glob("spike-fake-*.json"))) == 2
    with pytest.raises(SystemExit):
        load.main(["spike", f"out={runs}"])
    assert [f.name for f in runs.iterdir()] == ["spike-fake-base.json"]


def test_grant_order_is_read_from_the_events_rows_in_seq_order():
    """A machine waits from the row that says it joined the queue to its grant."""
    sent = [("b0", "batch"), ("b1", "batch"), ("b2", "batch"), ("i1", "interactive")]
    joined = {"b0": 1, "b1": 2, "b2": 3, "i1": 5}
    assert order(sent, joined, g := {"b0": 4, "i1": 6, "b1": 7, "b2": 8}, g) == (0, 0)
    assert order(sent, joined, g := {"b0": 4, "b2": 6, "b1": 7, "i1": 8}, g) == (2, 1)
    assert order(sent, joined, g := {"b0": 4, "b1": 6, "i1": 7, "b2": 8}, g) == (1, 0)
    assert order(sent, joined, g := {"b1": 4, "b0": 6, "i1": 7, "b2": 8}, g) == (1, 1)
    assert order(sent, joined, g := {"b0": 4, "b1": 6, "b2": 7}, g) == (2, 0)
    late = joined | {"b0": 9}
    assert order(sent, late, g := {"b1": 4, "i1": 6, "b0": 10, "b2": 11}, g) == (0, 0)


def test_grant_order_is_unproven_when_the_log_lacks_a_joining_or_a_grant():
    sent = [("b0", "batch"), ("i1", "interactive")]
    said = "slot_wanted missing for 1 of 2 machines granted"
    assert order(sent, {"b0": 1}, {"b0": 2, "i1": 3}, ["b0", "i1"]) == said
    said = "slot_granted missing for 1 of 2 machines that ran"
    assert order(sent, {"b0": 1, "i1": 2}, {"b0": 3}, ["b0", "i1"]) == said
    run = {"scenario": "queue", "runtime": {"kind": "fake"},
           "values": {"batch_out_of_order": None}}  # fmt: skip
    assert verdicts(run, {}) == [("batch_out_of_order none against 0 unproven", True)]
    assert verdict([0, None], 0) == "unproven" and verdict([1, None], 0) == "fail"
