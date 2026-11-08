import json
import shutil
import sys
from pathlib import Path

from hostbox.bench.compare import Side, compare, rank_sum_p
from hostbox.bench.run import compared

ROOT = Path(__file__).parents[2]
RECORDED = Path(__file__).with_name("recorded-same-commit.json")


def recorded():
    found = json.loads(RECORDED.read_text())
    return Side(found["base"]), Side(found["head"])


def slower(side, by):
    return Side([[ms * by for ms in round] for round in side.rounds])


def test_planted_regression_fails():
    base, head = recorded()
    verdict = compare(base, slower(head, 1.5))
    assert verdict["verdict"] == "regression"
    assert verdict["ratio"] > 1.15
    assert verdict["p"] < 0.01


def test_same_distribution_passes():
    base, head = recorded()
    assert compare(base, head)["verdict"] == "no_regression"
    assert compare(head, base)["verdict"] == "no_regression"


def test_error_in_either_side_is_inconclusive():
    base, head = recorded()
    broken = Side(head.rounds, errors=1)
    assert compare(base, broken)["verdict"] == "inconclusive"
    assert compare(broken, head)["verdict"] == "inconclusive"
    assert "p" not in compare(base, broken)


def test_a_slowdown_under_the_ratio_passes():
    base = Side([[100.0 + i] for i in range(10)])
    assert compare(base, slower(base, 1.1))["verdict"] == "no_regression"


def test_a_ratio_alone_is_not_enough():
    base = Side([[100.0], [101.0], [300.0], [99.0]])
    head = Side([[120.0], [90.0], [130.0], [80.0]])
    assert compare(base, head)["verdict"] == "no_regression"


def test_rank_sum_is_exact():
    assert rank_sum_p([1.0, 2.0], [3.0, 4.0]) == 1 / 6
    assert rank_sum_p([3.0, 4.0], [1.0, 2.0]) == 1


def test_rank_sum_handles_ties():
    assert rank_sum_p([1.0, 1.0], [1.0, 1.0]) == 1


def planted_copy(tmp_path, delay):
    """A base checkout: its own hostbox, a slower exec, and this venv's python."""
    base = tmp_path / "base"
    ignore = shutil.ignore_patterns("__pycache__")
    shutil.copytree(ROOT / "hostbox", base / "hostbox", ignore=ignore)
    (base / ".venv").symlink_to(sys.prefix)
    fake = base / "hostbox/runtime/fake.py"
    line = "async def exec(self, instance_id: str, spec: base.ExecSpec) -> _Process:\n"
    text = fake.read_text()
    assert line in text
    slow = f"{line}        __import__('time').sleep({delay})\n"
    fake.write_text(text.replace(line, slow))
    return base


def test_each_daemon_runs_its_own_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    delay_ms = 40
    base = planted_copy(tmp_path, delay_ms / 1000)
    found = compared(base, "fake", "exec", 2, 3)
    assert found["base_median"] - found["head_median"] > delay_ms / 2
