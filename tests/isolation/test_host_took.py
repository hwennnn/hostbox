from time import monotonic, sleep
from unittest.mock import Mock

import pytest

from hostbox.isolation import lab as lab_module
from hostbox.isolation.attacks import Attack
from hostbox.isolation.lab import NEIGHBOUR_WORK, Lab

QUIET_RUN = 0.002
SLOWED = "the neighbour slowed"
QUIET_HOST = "run again on a quiet host"


def ticks(steal, total):
    return f"cpu  {total - steal} 0 0 0 0 0 0 {steal} 0 0\n"


class Host:
    """A neighbour whose runs take `slow` seconds while the attack runs and cost it
    `cost` times its CPU then, with `background` microseconds of CPU each second
    whatever it runs, on a host whose steal counter moves by `stolen`."""

    def __init__(self, cost=1, slow=0.02, background=0, stolen=0.0, cgroup=True):
        self.cost, self.slow, self.background = cost, slow, background
        self.stolen, self.cgroup, self.began = stolen, cgroup, monotonic()
        self.attacking, self.used, self.steal, self.total = False, 0, 0, 0

    def exec(self, machine, body):
        if body.get("cmd") == NEIGHBOUR_WORK:
            sleep(self.slow if self.attacking else QUIET_RUN)
            self.used += 1000 * (self.cost if self.attacking else 1)
            self.total += 100
            self.steal += int(100 * self.stolen) if self.attacking else 0
            return {"exitCode": 0, "stdout": ""}
        if machine.endswith("third"):
            return {"exitCode": 0, "stdout": "third\n"}
        used = self.used + self.background * (monotonic() - self.began)
        said = f"usage_usec {int(used)}\n" if self.cgroup else ""
        return {"exitCode": 0, "stdout": said + ticks(self.steal, self.total)}

    def strike(self, *_):
        self.attacking = True
        return {}


def contained(host, monkeypatch, held=True, watch=1):
    client = Mock()
    client.host.return_value = {"capabilities": {"diskLimit": True}}
    client.machine.return_value = {"id": "m", "state": "stopped"}
    client.exec.side_effect = host.exec
    monkeypatch.setattr(lab_module, "Client", lambda *_: client)
    lab = Lab(client, watch_seconds=watch, baseline_seconds=1)
    return lab.contain(Attack(7, "Spin", host.strike, lambda _: held))


def slowed(report):
    assert report.unproven is None
    return next(problem for problem in report.problems if SLOWED in problem)


def test_a_neighbour_the_attack_made_pay_twice_its_cpu_still_fails_the_row(
    monkeypatch,
):
    report = contained(Host(cost=2, slow=0.03), monkeypatch)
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
