import json
import shutil

from hostbox.bench.slo import END, RUNS, SLO, START, generated, target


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
