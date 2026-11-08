from hostbox.bench.report import Sample, busy_note, over_ceiling, summarize


def good(*totals, side="hostbox"):
    return [Sample(side, total, {}, None) for total in totals]


def test_run_with_an_error_reports_no_percentile():
    samples = good(100, 110, 120) + [Sample("hostbox", None, {}, "wrong output")]
    summary = summarize(samples)
    assert summary["percentiles"] is None
    assert summary["error_count"] == 1
    assert summary["sample_count"] == 4
    assert summary["status"] == "errors"


def test_an_error_on_the_raw_side_reports_no_percentile_either():
    samples = good(100, 110) + [Sample("raw", None, {}, "engine refused")]
    summary = summarize(samples)
    assert summary["percentiles"] is None
    assert summary["status"] == "errors"


def test_sample_under_the_raw_floor_fails_the_run():
    samples = good(150, 170, 90) + good(100, 120, 130, side="raw")
    summary = summarize(samples)
    assert summary["status"] == "under_the_floor"
    assert summary["percentiles"] is None


def test_clean_run_reports_percentiles_and_overhead():
    samples = good(*range(120, 140)) + good(*range(100, 120), side="raw")
    summary = summarize(samples)
    assert summary["status"] == "ok"
    assert summary["percentiles"] == {"p50": 129.5, "p95": 138, "min": 120, "max": 139}
    assert summary["raw_percentiles"]["p50"] == 109.5
    assert summary["overhead_ms"] == 20


def test_a_run_with_no_raw_side_has_no_floor():
    summary = summarize(good(5, 6, 7))
    assert summary["status"] == "ok"
    assert summary["raw_percentiles"] is None
    assert summary["overhead_ms"] is None


def test_a_run_with_no_samples_measured_nothing():
    summary = summarize([])
    assert summary["status"] == "no_samples"
    assert summary["percentiles"] is None
    assert "no_samples" in over_ceiling({"scenario": "exec", **summary})


def test_a_busy_host_says_what_that_does():
    assert busy_note([65.7, 41, 41], [50.2, 44, 42], 14).startswith("busy: load 65.7")
    assert busy_note([3.1, 2, 2], [2.9, 2, 2], 14) is None


def test_phases_report_their_own_medians_and_share():
    samples = [Sample("hostbox", 100, {"exec": 20}, None)]
    samples += [Sample("hostbox", 120, {"exec": 30}, None)]
    assert summarize(samples)["phases"]["hostbox"] == {
        "exec": {"p50": 25, "share": 0.23}
    }


def run(scenario, status="ok", p95=100.0):
    return {"scenario": scenario, "status": status, "percentiles": {"p95": p95}}


def test_ceilings_say_what_went_over():
    assert over_ceiling(run("create-exec", p95=1999)) is None
    assert "2000" in over_ceiling(run("create-exec", p95=2001))
    assert over_ceiling(run("exec", p95=499)) is None
    assert "500" in over_ceiling(run("exec", p95=501))


def test_any_error_breaks_a_ceiling():
    assert "errors" in over_ceiling(run("exec", status="errors"))


def test_a_raw_only_run_reports_the_floor():
    summary = summarize(good(100, 120, side="raw"))
    assert summary["status"] == "ok"
    assert summary["percentiles"] is None
    assert summary["raw_percentiles"]["p50"] == 110


def test_only_a_create_has_a_floor_to_fall_under():
    samples = good(30, 50, 70) + good(40, 45, 60, side="raw")
    assert summarize(samples, floored=False)["status"] == "ok"
    assert summarize(samples)["status"] == "under_the_floor"
