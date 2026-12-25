import json
from pathlib import Path

from hostbox.bench.table import END, START, generated, rewrite

ROOT = Path(__file__).parents[2]
PERF = ROOT / "docs/perf"


HOST = {"arch": "aarch64", "virtual": True, "cpus": 4, "memory_bytes": 8307032064}


def run(**fields):
    return {
        "host": HOST,
        "scenario": "exec", "commit": "abc", "status": "ok", "error_count": 0,
        "sample_count": 4, "settings": {"samples": 2},
        "runtime": {"kind": "docker", "version": "29"},
        "percentiles": {"p50": 10.0, "p95": 20.0},
        "samples": [{"side": "hostbox"}] * 2 + [{"side": "raw"}] * 2,
        "raw_percentiles": {"p50": 8.0, "p95": 9.0}, "overhead_ms": 2.0,
    } | fields  # fmt: skip


def write(root, *runs):
    (root / "host").mkdir()
    lines = "".join(json.dumps(line) + "\n" for line in runs)
    (root / "host/one.jsonl").write_text(lines)


def test_table_matches_runs():
    text = (PERF / "README.md").read_text()
    found = text.split(START)[1].split(END)[0].strip()
    assert found == generated(PERF).strip()


def test_a_row_gives_the_median_and_range_of_the_runs(tmp_path):
    write(tmp_path, run(), run(percentiles={"p50": 14.0, "p95": 30.0}))
    row = generated(tmp_path).splitlines()[-1]
    assert "| exec | docker 29 | abc | 2 |" in row
    assert "12.0 (10.0 to 14.0)" in row


def test_a_row_says_what_the_host_is_and_not_its_name(tmp_path):
    write(tmp_path, run())
    row = generated(tmp_path).splitlines()[-1]
    assert row.startswith("| arm64 VM, 4 CPUs, 8 GiB | exec |")
    bare = HOST | {"arch": "x86_64", "virtual": False}
    (tmp_path / "host/one.jsonl").write_text(json.dumps(run(host=bare)))
    row = generated(tmp_path).splitlines()[-1]
    assert row.startswith("| amd64 machine, 4 CPUs, 8 GiB |")


def test_a_run_with_an_error_shows_no_percentile(tmp_path):
    write(tmp_path, run(status="errors", error_count=1, percentiles=None))
    row = generated(tmp_path).splitlines()[-1]
    assert "| 1 |" in row
    assert "10.0" not in row


def test_a_row_gives_the_stop_inside_start_exec(tmp_path):
    phases = {"hostbox": {"stop": {"p50": 33.0, "share": 0.2}}}
    write(tmp_path, run(scenario="start-exec", phases=phases))
    assert "| 33.0 (33.0 to 33.0) |" in generated(tmp_path)


def test_a_burst_row_gives_both_rates(tmp_path):
    rates = {"rate_per_second": 12.0, "raw_rate_per_second": 15.0}
    write(tmp_path, run(scenario="burst", **rates))
    assert "| 12.0, raw 15.0 |" in generated(tmp_path)


def test_a_failed_burst_gives_no_rate_even_from_an_older_file(tmp_path):
    rates = {"rate_per_second": 12.0, "raw_rate_per_second": 15.0}
    failed = {"status": "errors", "error_count": 1, "percentiles": None}
    write(tmp_path, run(scenario="burst", **rates, **failed))
    assert "| none |" in generated(tmp_path).splitlines()[-1]
    assert "12.0" not in generated(tmp_path)
    assert "15.0" not in generated(tmp_path)


def test_a_mixed_burst_row_counts_only_the_clean_runs(tmp_path):
    clean = {"rate_per_second": 12.0, "raw_rate_per_second": 15.0}
    failed = {"status": "errors", "error_count": 1, "percentiles": None}
    nothing = {"rate_per_second": None, "raw_rate_per_second": None}
    spoiled = run(scenario="burst", **failed, **nothing)
    write(tmp_path, run(scenario="burst", **clean), spoiled)
    assert "| 12.0, raw 15.0 |" in generated(tmp_path)


def test_a_burst_row_counts_the_samples_it_took_not_the_ones_asked_for(tmp_path):
    asked = {"samples": 20, "n": 1}
    taken = [{"side": "hostbox"}, {"side": "raw"}]
    write(tmp_path, run(scenario="burst", settings=asked, samples=taken))
    assert "| burst n=1 | docker 29 | abc | 1 | 1 | 0 |" in generated(tmp_path)


def test_rewrite_keeps_the_hand_written_text(tmp_path):
    write(tmp_path, run())
    (tmp_path / "README.md").write_text(f"above\n{START}\nold\n{END}\nbelow\n")
    rewrite(tmp_path)
    text = (tmp_path / "README.md").read_text()
    assert text.startswith("above\n") and text.endswith("below\n")
    assert "old" not in text


def test_the_comparison_job_blocks_only_after_its_calibration():
    workflow = (ROOT / ".github/workflows/check.yml").read_text()
    job = workflow.split("\n  bench:\n")[1].split("\n  kvm:\n")[0]
    calibrated = (PERF / "calibration.md").exists()
    assert ("continue-on-error: true" in job) is not calibrated
