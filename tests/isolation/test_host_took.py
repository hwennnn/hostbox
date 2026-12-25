from math import inf
from time import sleep
from unittest.mock import Mock

import pytest

from hostbox.isolation import lab as lab_module
from hostbox.isolation.attacks import Attack
from hostbox.isolation.lab import NEIGHBOUR_WORK, SPENT, Lab, neighbour_slowed

QUIET_RUN = 0.002
SLOWED = "the neighbour slowed"
QUIET_HOST = "run again on a quiet host"


def ticks(steal, total):
    return f"cpu  {total - steal} 0 0 0 0 0 0 {steal} 0 0\n"


class Host:
    """A neighbour whose runs take `slow` seconds through the lab's watch and cost it
    `cost` times its CPU then, with `background` microseconds of CPU each second
    whatever it runs, on a host whose steal counter moves by `stolen` then, until the
    lab's `until`th read of the CPU: its third ends the watch.

    The lab's clock is `now`, which only the neighbour's runs move, and the watch
    begins at the lab's second read of the CPU, so how long the test host takes to
    sleep or schedule a thread changes no number the lab reads."""

    def __init__(
        self, cost=1, slow=0.02, background=0, stolen=0.0, cgroup=True, timed=False,
        until=inf,
    ):  # fmt: skip
        self.cost, self.slow, self.background = cost, slow, background
        # timed: the neighbour spends CPU by the second, a whole CPU before the
        # watch and `cost` of them in it
        self.timed, self.stolen, self.cgroup = timed, stolen, cgroup
        self.clock, self.reads, self.used, self.steal, self.total = 0.0, 0, 0, 0, 0
        self.struck, self.until = None, until

    def now(self):
        return self.clock

    def exec(self, machine, body):
        watching = self.struck is not None and self.reads < self.until
        if body.get("cmd") == NEIGHBOUR_WORK:
            took = self.slow if watching else QUIET_RUN
            sleep(took)  # paces the lab's loops; the lab times the run by `now`
            self.clock += took
            self.used += 1000 * (self.cost if watching else 1)
            return {"exitCode": 0, "stdout": ""}
        if machine.endswith("third"):
            return {"exitCode": 0, "stdout": "third\n"}
        assert body.get("cmd") == SPENT, body
        self.reads += 1
        self.total += 100
        self.steal += int(100 * self.stolen) if watching else 0
        if self.reads == 2:
            self.struck = self.clock
        now = self.clock
        used = self.used + self.background * now
        if self.timed:
            struck = self.struck if watching else now
            used = 1e6 * (struck + self.cost * (now - struck))
        said = f"usage_usec {int(used)}\n" if self.cgroup else ""
        return {"exitCode": 0, "stdout": said + ticks(self.steal, self.total)}


def contained(host, monkeypatch, held=True, watch=1, calm_after=False):
    client = Mock()
    client.host.return_value = {"capabilities": {"diskLimit": True}}
    client.machine.return_value = {"id": "m", "state": "stopped"}
    client.exec.side_effect = host.exec
    monkeypatch.setattr(lab_module, "Client", lambda *_: client)
    monkeypatch.setattr(lab_module, "monotonic", host.now)
    lab = Lab(client, watch_seconds=watch, baseline_seconds=1)
    spin = Attack(7, "Spin", lambda *_: {}, lambda _: held, calm_after=calm_after)
    return lab.contain(spin)


def slowed(report):
    assert report.unproven is None
    return next(problem for problem in report.problems if SLOWED in problem)


def test_a_neighbour_the_attack_made_pay_twice_its_cpu_still_fails_the_row(
    monkeypatch,
):
    report = contained(Host(cost=2, slow=0.03, timed=True), monkeypatch)
    said = slowed(report)
    assert report.numbers["neighbour_cpu_per_second"] == pytest.approx(2, abs=0.2)
    assert "times the CPU each second" in said and QUIET_HOST in said


def test_background_cpu_and_fewer_runs_do_not_read_as_a_busy_host(monkeypatch):
    host = Host(slow=0.6, background=2000)
    report = contained(host, monkeypatch, watch=2)
    said = slowed(report)
    assert report.numbers["neighbour_cpu_per_second"] < 1
    assert QUIET_HOST not in said


def test_steal_that_moved_is_said_beside_a_slowed_neighbour(monkeypatch):
    said = slowed(contained(Host(stolen=0.2), monkeypatch))
    assert "Steal rose by 20%" in said and QUIET_HOST in said


def test_steal_is_read_where_the_guest_has_no_cpu_stat(monkeypatch):
    report = contained(Host(stolen=0.2, cgroup=False), monkeypatch)
    assert "neighbour_cpu_per_second" not in report.numbers
    assert report.numbers["steal_moved"] == pytest.approx(0.2, abs=0.01)
    assert "Steal rose" in slowed(report)


def test_a_neighbour_that_kept_up_prints_the_signs_and_holds(monkeypatch):
    report = contained(Host(slow=QUIET_RUN), monkeypatch)
    assert report.problems == [] and report.unproven is None
    assert report.numbers["steal_moved"] == 0
    assert report.numbers["neighbour_cpu_per_second"] == pytest.approx(1, abs=0.3)


def test_row_7_judges_the_watch_against_the_slower_calm_window():
    fast, slow = [0.02] * 50, [0.08] * 150
    assert not neighbour_slowed(fast, slow, slow)
    assert neighbour_slowed(fast, slow, fast)
    assert neighbour_slowed(slow, [0.3] * 150, slow)
    assert neighbour_slowed(fast, slow)


def test_a_host_that_slowed_from_the_watch_on_holds_with_a_calm_window_after(
    monkeypatch,
):
    report = contained(Host(slow=0.03), monkeypatch, calm_after=True)
    assert report.problems == [] and report.unproven is None
    assert report.numbers["neighbour_p95_after_s"] >= 0.03


def test_a_neighbour_slowed_only_while_the_attack_ran_still_fails(monkeypatch):
    report = contained(Host(slow=0.03, until=3), monkeypatch, calm_after=True)
    slowed(report)
    assert report.numbers["neighbour_p95_after_s"] < 0.01
