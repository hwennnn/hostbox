import json
import shutil
from pathlib import Path

from hostbox.bench.slo import (
    END,
    NO_LOAD,
    RUNS,
    SLO,
    START,
    generated,
    groups,
    table,
    target,
)


def test_a_latency_target_is_the_worst_run_times_1_25_rounded_up_to_two_figures():
    assert target("create_to_ready_p95_ms", [100, 120, 97]) == 150
    assert target("exec_p95_ms", [8.33]) == 11
    assert target("exec_p95_ms", [0.123]) == 0.16
    assert target("exec_p95_ms", [None, 4.0]) == 5
    assert target("errors", [0, 3]) == 0
    assert target("drift", [1.9]) == 1.25


def test_a_whole_second_wait_has_a_target_of_at_least_one_second():
    assert target("queue_wait_p95_ms", [0, 0, 0]) == 1000
    assert target("queue_wait_p95_ms", [2000]) == 2500


def test_slo_md_holds_what_the_committed_runs_make():
    assert any(RUNS.glob("*.json")), "no committed runs"
    block = SLO.read_text().split(START)[1].split(END)[0]
    assert block.strip() == generated(RUNS).strip()


def test_a_changed_raw_value_changes_the_table(tmp_path):
    shutil.copytree(RUNS, tmp_path, dirs_exist_ok=True)
    first = sorted(tmp_path.glob("spike-*.json"))[0]
    run = json.loads(first.read_text())
    run["values"]["errors"] = 1
    first.write_text(json.dumps(run))
    assert generated(tmp_path) != generated(RUNS)
    assert "| errors | zero | 1, 0, 0, 0, 0 | 0 | fail |" in generated(tmp_path)


def test_a_measure_one_run_lacks_is_unproven_for_it_and_never_dropped():
    old = {"host": {}, "settings": {}, "values": {"drift": 1.0, "gone_ms": 5}}
    new = {"host": {}, "settings": {}, "values": {"drift": 1.0, "errors": 2}}
    runs = [(Path("old.json"), old), (Path("new.json"), new)]
    made = table(("churn", "fake"), runs)
    assert "| gone_ms | worst run x 1.25 | 5, none | 6.3 | unproven |" in made
    assert "| errors | zero | none, 2 | 0 | fail |" in made
    assert "| drift | as ops.md says | 1, 1 | 1.25 | pass |" in made


def test_a_run_without_load_records_cannot_fail_drift():
    """The committed churn runs measured no load; a new one that could not prove
    its drift leaves the row unproven, not failed on the old values."""
    runs = groups(RUNS)[("churn", "fake")]
    loaded = {"windows": [{}, {}]}
    new = runs[0][1] | {"values": runs[0][1]["values"] | {"drift": None}}
    new |= {"samples": loaded}
    made = table(("churn", "fake"), [*runs, (Path("new.json"), new)])
    raw = ", ".join(f"{r['values']['drift']:g}" for _, r in runs)
    assert f"| drift | as ops.md says | {raw}, none | 1.25 | unproven |" in made
    assert made.count(NO_LOAD) == 1
    failed = new | {"values": new["values"] | {"drift": 2.0}}
    assert "| 1.25 | fail |" in table(("churn", "fake"), [*runs, (Path("n"), failed)])
    held = [(f, r | {"values": r["values"] | {"drift": 1.1}}) for f, r in runs]
    passed = "| drift | as ops.md says | 1.1, 1.1, 1.1, 1.1, 1.1 | 1.25 | pass |"
    assert passed in table(("churn", "fake"), held)
