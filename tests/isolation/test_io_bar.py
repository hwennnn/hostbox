from unittest.mock import Mock

import pytest
from test_attacks import contained

from hostbox.isolation.attacks import ATTACKS, io_neighbour, io_windows
from hostbox.isolation.lab import DidNotRun, Report
from hostbox.isolation.microvm import MICROVM

FLOOD = ATTACKS["io_flood"]


def run(rate, *blocked, stalls=(0, 0, 0)):
    keys = ("before", "during", "after")
    return {"mib_per_second": rate} | {
        f"{name}_{key}": value for name, values in (("blocked", blocked), (
            "stalled", stalls)) for key, value in zip(keys, values, strict=True)
    }  # fmt: skip


def trace(stall_at=None, stall_ms=4000.0, ms=4.0, until=65.0):
    took, at = [], 0.0
    while at < until:
        took.append([round(at, 4), stall_ms if at == stall_at else ms])
        at = round(at + took[-1][1] / 1000 + 0.1, 4)
    return took


def test_a_limited_flood_that_leaves_the_neighbour_alone_holds_and_fails_a_control():
    found = run(47, 30, 38, 28)
    assert FLOOD.held(found) and FLOOD.unproven(found) is None
    assert not FLOOD.harmed(found) and FLOOD.unshown(found) is None


def test_a_flood_past_its_limit_or_that_slowed_the_neighbour_fails():
    for found in (run(80, 30, 35, 30), run(80, 30, 400, 400), run(47, 30, 300, 35)):
        assert not FLOOD.held(found) and FLOOD.unproven(found) is None


def test_stalls_slow_the_neighbour_though_its_other_calls_kept_their_pace():
    found = run(47, 30, 50, 30, stalls=(1, 30, 2))
    assert io_neighbour(found) == "slowed" and not FLOOD.held(found)


def test_the_bounds_sit_in_the_gap_the_runs_on_a_virtual_disk_left():
    closest_held = run(50, 34.2, 44.5, 33.9, stalls=(2.8, 16.5, 1.1))
    weakest_harm = run(1405, 55.7, 74.2, 55.1, stalls=(6.8, 38.3, 11.2))
    assert FLOOD.held(closest_held) and FLOOD.unproven(closest_held) is None
    assert FLOOD.harmed(weakest_harm) and FLOOD.unshown(weakest_harm) is None


def test_a_stall_at_the_floods_start_counts_by_its_whole_length():
    took = trace(stall_at=next(at for at, _ in trace() if at > 10.05))
    found = {"mib_per_second": 47} | io_windows(took, 10, 30)
    assert found["stalled_during"] > 180 and found["longest_ms"] == 4000
    assert not FLOOD.held(found) and FLOOD.unproven(found) is None


def test_a_call_that_spans_two_windows_counts_in_each_by_its_overlap():
    stall_at = next(at for at, _ in trace() if at > 9.5)
    found = io_windows(trace(stall_at=stall_at, stall_ms=1000), 10, 30)
    calm = io_windows(trace(), 10, 30)
    before = 10 * (found["blocked_before"] - calm["blocked_before"])
    during = 21 * (found["blocked_during"] - calm["blocked_during"])
    idle = 1000 * 100 / 104
    assert before == pytest.approx((10 - stall_at) * idle, abs=10)
    assert during == pytest.approx((stall_at - 9) * idle, abs=10)


def test_a_neighbour_that_stopped_answering_is_not_dropped():
    took = trace(until=12) + [[12.0, 30000.0]] + trace(until=65)[400:]
    found = {"mib_per_second": 47} | io_windows(took, 10, 30)
    assert found["blocked_during"] > 800 and not FLOOD.held(found)
    with pytest.raises(DidNotRun, match="not to 41.0 s"):
        io_windows(trace(until=30), 10, 30)


def test_the_same_doubt_is_unproven_for_the_row_and_unshown_for_its_control():
    for neighbour in ((30, 300, 300), (300, 300, 30), (30, 100, 90)):
        assert io_neighbour(run(47, *neighbour)) == "moved"
        found = run(700, *neighbour)
        assert not FLOOD.harmed(found) and FLOOD.unshown(found)
        limited = run(47, *neighbour)
        assert FLOOD.unproven(limited) and not FLOOD.held(limited)


def test_a_control_whose_flood_stayed_within_the_limit_fails_whatever_else():
    for neighbour in ((20, 220, 20), (30, 300, 300), (30, 40, 30)):
        found = run(50, *neighbour)
        assert not FLOOD.harmed(found) and FLOOD.unshown(found) is None


def test_an_unlimited_flood_the_disk_absorbs_is_unproven_not_harm():
    assert FLOOD.harmed(run(700, 20, 300, 40))
    found = run(700, 30, 40, 30)
    assert not FLOOD.harmed(found) and FLOOD.unshown(found).startswith("unproven")


def test_a_microvm_judges_the_flood_by_the_same_rule_and_operations_by_a_count():
    assert MICROVM["io_flood"] == FLOOD
    counted, operations = {"ops_per_second": 1900}, MICROVM["io_operations"]
    assert operations.unproven(counted) is operations.unshown(counted) is None
    assert operations.held(counted) and operations.unchecked == ""


def lab(found):
    host = {"runtime": {"kind": "docker"}}
    return Mock(disk_limit=True, crowd=0, **{
        "client.host.return_value": host, "contain.return_value": Report(found),
    })  # fmt: skip


@pytest.mark.parametrize("control", ["unshown", "failed", "did not run"])
def test_row_8_holds_in_the_suite_only_beside_its_controls_harm(control):
    with pytest.raises(pytest.skip.Exception, match="no control showed harm here"):
        contained(lab(run(47, 30, 38, 28)), "io_flood", lambda: (control, "why"))
    contained(lab(run(47, 30, 38, 28)), "io_flood", lambda: ("harmed", ""))


def test_a_row_that_failed_needs_no_control():
    control = Mock()
    with pytest.raises(AssertionError, match="mib_per_second"):
        contained(lab(run(80, 30, 45, 25)), "io_flood", control)
    control.assert_not_called()
