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
    said = [x for x in done.stdout.splitlines() if x.startswith(f"load: {name} ")]
    assert sorted(x.split()[2] for x in said) == sorted(values)
    assert done.returncode == (1 if any(x.endswith(" fail") for x in said) else 0)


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


def test_grant_order_is_judged_grant_by_grant():
    sent = [("b0", "batch"), ("b1", "batch"), ("b2", "batch"), ("i1", "interactive")]
    assert order(sent, [["b0"], ["i1"], ["b1"], ["b2"]]) == (0, 0)
    assert order(sent, [["b0"], ["b2"], ["b1"], ["i1"]]) == (2, 1)
    assert order(sent, [["b0"], ["b1"], ["i1"], ["b2"]]) == (1, 0)


def test_two_grants_seen_in_one_round_leave_the_order_unproven():
    sent = [("b0", "batch"), ("b1", "batch"), ("b2", "batch"), ("i1", "interactive")]
    assert order(sent, [["b0"], ["b2", "b1", "i1"]]) is None
    assert order(sent, [["b0", "b1"], ["i1"], ["b2"]]) == (0, 0)
    assert order(sent, [["b0", "b2"], ["i1"], ["b1"]]) == (0, 1)
    run = {"scenario": "queue", "runtime": {"kind": "fake"},
           "values": {"batch_out_of_order": None}}  # fmt: skip
    assert verdicts(run, {}) == [("batch_out_of_order none against 0 unproven", True)]
    assert verdict([0, None], 0) == "unproven" and verdict([1, None], 0) == "fail"
