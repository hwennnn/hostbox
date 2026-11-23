import os

import pytest

from hostbox.bench import load
from hostbox.bench.load import cpu_time, drift, evidence, windows
from hostbox.bench.slo import verdict

OTHER = "other work's share of the host's CPUs"
STALLED = "the share of the time a thread waited for a CPU"
NO_COUNT = "this host keeps no count of other work's CPU time"
TICKS, STALLS = (0, 30, 150, 180), (0, 0, 0, 6)


def reading(t, other=0.0, cpus=8, own=0.1, stalled=None, linux=True):
    """Counters at `t`: hostboxd spends `own` CPU seconds a second and the bench
    half that; `other` is the CPU seconds other work has used by then."""
    ours = t * own * 1.5
    host = {"busy": ours + other, "total": cpus * t} if linux else {}
    return {
        "at": t, "hostboxd": t * own, "bench": t * own / 2, "busy": None,
        "total": None, "stalled": stalled, **host,
    }  # fmt: skip


def edges(span=180.0, late=0.0, **each):
    ticks = (0, span / 6, span * 5 / 6, span)
    return [reading(t + late if t else 0, **each) for t in ticks]


def creates(span: float, first_ms: float, last_ms: float) -> list[tuple]:
    ats = [t / 2 for t in range(int(span * 2))]
    return [(at, first_ms if at < span / 2 else last_ms) for at in ats]


def judged(first_ms, last_ms, read, span=180.0):
    value, why = drift(*windows(creates(span, first_ms, last_ms), read))
    return value, why, verdict([value], 1.25)


def bursts(cpus: int) -> tuple[list, list]:
    """Quiet until 150 s, then 16 runnable threads for 0.5 to 4.5 s of every 5 s,
    which the creates they meet take twice as long through."""
    on = [i / 100 for i in range(18000) if i >= 15000 and 50 <= i % 500 < 450]
    used = min(16, cpus) / 100
    read = [reading(t, sum(used for x in on if x < t), cpus) for t in TICKS]
    slow = [t >= 1500 and 5 <= t % 50 < 45 for t in range(1800)]
    made = [(t / 10, 200 if s else 100) for t, s in enumerate(slow)]
    return made, read


@pytest.mark.parametrize(
    ("cpus", "said"),
    [
        (8, f"{OTHER} was 0.8 in a window, over 0.5"),
        (32, f"{OTHER} moved from 0 to 0.4, by more than 0.1"),
    ],
)
def test_load_between_the_readings_leaves_drift_unproven(cpus, said):
    made, read = bursts(cpus)
    first, last = windows(made, read)
    assert (first["p95Ms"], last["p95Ms"]) == (100, 200)
    assert drift(first, last) == (None, said)


@pytest.mark.parametrize(
    ("first_ms", "last_ms", "read", "value", "said", "word"),
    [
        (100, 200, edges(other=0), 2.0, None, "fail"),
        (100, 105, edges(other=0), 1.05, None, "pass"),
        (100, 200, [reading(t, other=2.4 * t) for t in TICKS], 2.0,
         None, "fail"),
        (100, 200, [reading(t, stalled=s) for t, s in zip(TICKS, STALLS, strict=True)],
         None, f"{STALLED} moved from 0 to 0.2, by more than 0.1", "unproven"),
        (100, 200, edges(linux=False), None,
         f"drift 2, but {NO_COUNT}, so other work could make it", "unproven"),
        (100, 105, edges(linux=False), 1.05, None, "pass"),
    ],
    ids=["quiet-drifts", "quiet-holds", "steady-other-work", "stalled-moved",
         "no-count-fails", "no-count-holds"],
)  # fmt: skip
def test_drift_is_judged_only_on_cpu_counts_over_each_window(
    first_ms, last_ms, read, value, said, word
):
    assert judged(first_ms, last_ms, read) == (value, said, word)


def test_the_runs_own_cpu_is_not_other_work():
    """hostboxd spending three times the CPU in the last window is no host load."""
    read, extra = edges(), 0.2 * 30
    read[3] = read[3] | {k: read[3][k] + extra for k in ("hostboxd", "busy")}
    first, last = windows(creates(180, 100, 200), read)
    assert (first["otherShare"], last["otherShare"]) == (0.0, 0.0)
    assert drift(first, last) == (2.0, None)


@pytest.mark.parametrize("late", [0, 0.001, 0.9])
def test_cpu_and_creates_are_counted_between_the_same_readings(late):
    first, last = windows(creates(120, 100, 100), edges(120, late))
    assert first["between"] == [0, 20 + late] and last["between"][0] == 100 + late
    assert first["creates"] == len([t for t in range(240) if t / 2 < 20 + late])
    assert first["cpuSeconds"] == pytest.approx((20 + late) / 10, abs=1e-3)
    each = first["cpuSeconds"] * 1000 / first["creates"]
    assert first["cpuPerCreateMs"] == pytest.approx(each, abs=0.05)


def test_a_run_that_stopped_early_has_no_last_window():
    first, last = windows(creates(180, 100, 100)[:100], edges()[:2] + [reading(50)])
    assert (first["creates"], last["creates"]) == (60, 0)
    assert drift(first, last) == (None, None)


def test_each_window_records_its_cpu_and_the_shares():
    first, last = windows(creates(180, 100, 100), edges(other=0, stalled=0))
    assert first == {
        "between": [0, 30], "p95Ms": 100, "creates": 60, "cpuSeconds": 3.0,
        "cpuPerCreateMs": 50.0, "otherShare": 0.0, "stalledShare": 0.0,
        "waitedShare": None,
    }  # fmt: skip
    assert last == first | {"between": [150, 180]}


def test_hostboxds_cpu_per_create_is_evidence_with_no_verdict():
    made = [(at, ms) for at, ms in creates(180, 100, 200) if at < 90 or at % 1 == 0]
    first, last = windows(made, edges())
    assert (first["cpuPerCreateMs"], last["cpuPerCreateMs"]) == (50.0, 100.0)
    assert evidence({"samples": {"windows": [first, last]}}) == [
        "hostboxd's CPU per create 50 ms and 100 ms in the first and last windows, "
        "evidence with no target"
    ]
    assert evidence({"samples": []}) == evidence({"samples": {"kills": []}}) == []


def test_the_host_cpu_comes_from_proc_stat_and_pressure(monkeypatch, tmp_path):
    stat, psi = tmp_path / "stat", tmp_path / "cpu"
    stat.write_text("cpu  100 20 30 800 50 5 5 10 7 0\ncpu0 1 2 3 4 5 6 7 8 0 0\n")
    psi.write_text("some avg10=0.00 avg60=0.00 avg300=0.00 total=2500000\n")
    monkeypatch.setattr(load, "PROC_STAT", stat)
    monkeypatch.setattr(load, "PRESSURE", psi)
    tick = os.sysconf("SC_CLK_TCK")
    found = {"busy": 170 / tick, "total": 1020 / tick, "waited": 50 / tick}
    assert load.host_cpu() == found | {"stalled": 2.5}
    monkeypatch.setattr(load, "PROC_STAT", tmp_path / "gone")
    monkeypatch.setattr(load, "PRESSURE", tmp_path / "gone")
    assert set(load.host_cpu().values()) == {None}


def test_cpu_time_reads_a_process_from_proc_or_ps(monkeypatch, tmp_path):
    assert cpu_time(os.getpid()) >= 0
    stat = tmp_path / "stat"
    stat.write_text("7 (a (b) c) S " + "0 " * 10 + "250 150 3000 600\n")
    monkeypatch.setattr(load, "Path", lambda _: stat)
    # With the helpers it started and waited for.
    assert cpu_time(7) == 4000 / os.sysconf("SC_CLK_TCK")
    monkeypatch.setattr(load, "Path", lambda _: tmp_path / "gone")
    monkeypatch.setattr(load, "text", lambda *_: "1-02:03:04.50")
    assert cpu_time(7) == 86400 + 2 * 3600 + 3 * 60 + 4.5
    monkeypatch.setattr(load, "text", lambda *_: "")
    assert cpu_time(7) is None


def test_a_remote_churn_says_the_hosts_load_is_out_of_sight(monkeypatch, tmp_path):
    from tests.load.test_load_ownership import Remote

    monkeypatch.setenv("HOSTBOX_URL", "http://remote.invalid")
    monkeypatch.setattr(load.Client, "from_env", Remote)
    monkeypatch.setattr(load, "DISK_SECONDS", 0)
    run = load.measure("churn", {"minutes": 0.002})
    assert run["values"]["drift"] is None
    assert run["unproven"]["drift"] == "a remote host's load is out of sight"
    assert [w["otherShare"] for w in run["samples"]["windows"]] == [None, None]
    assert run["samples"]["creates"]


def test_a_host_waiting_for_its_disk_leaves_drift_unproven():
    """Two CPUs, and in the last window 70 percent of their time waits for a disk."""
    read = [reading(t, cpus=2) | {"waited": w} for t, w in
            ((0, 0.0), (30, 0.0), (150, 0.0), (180, 42.0))]  # fmt: skip
    good = [(t + 0.5, 100.0 if t < 150 else 200.0) for t in range(180)]
    first, last = load.windows(good, read)
    assert (first["waitedShare"], last["waitedShare"]) == (0, 0.7)
    value, why = load.drift(first, last)
    assert value is None and "waiting for a disk was 0.7 in a window" in why
