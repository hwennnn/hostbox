import json
from dataclasses import replace

import pytest
from test_small_pool import FACTS

from hostbox.cli import doctor
from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.install import Options

# FACTS gives a budget of 11776 MiB: 15300 available less 3276 of headroom.
INSTALLED = replace(
    FACTS, install_id="i1", quota_mount=True, data_mounted=True, data_empty=False
)
GREW = replace(INSTALLED, mem_available_mib=9000)  # 5632 MiB left after headroom
HINT = "sudo hostbox host resize"
SHORT = (
    "5632 MiB is left after the headroom, under the 11776 MiB the pool may still take"
)


def run(box, monkeypatch, capsys, facts, held=None, *argv):
    asked = []

    def holding(_):
        asked.append(True)
        return held

    for module in (cli, doctor):
        monkeypatch.setattr(module, "target", lambda: box)
        monkeypatch.setattr(module, "probe", lambda: facts)
        monkeypatch.setattr(module, "held", holding)
    capsys.readouterr()
    code = main(list(argv))
    out = capsys.readouterr()
    assert "Traceback" not in out.err
    return code, out.out, asked


@pytest.fixture
def installed(box, machine, release):
    host.install(box, release, FACTS)
    return box


def test_a_pool_that_fits_says_nothing_new(installed, monkeypatch, capsys):
    for argv in (["doctor"], ["host", "status"]):
        code, out, asked = run(installed, monkeypatch, capsys, INSTALLED, 0, *argv)
        assert code == 0 and HINT not in out and "may still take" not in out
        assert asked == []
    _, out, _ = run(installed, monkeypatch, capsys, INSTALLED, 0, "doctor", "--json")
    found = json.loads(out)
    assert found["findings"][5]["verdict"] == "ok"
    assert found["pool_memory"]["short_mib"] == 0


def test_a_neighbour_that_grew_warns_with_both_numbers(installed, monkeypatch, capsys):
    code, out, asked = run(installed, monkeypatch, capsys, GREW, 0, "doctor")
    assert code == 0 and asked == [True]
    assert f"9000 of 16384 MiB available; {SHORT}; {HINT}" in out
    _, out, _ = run(installed, monkeypatch, capsys, GREW, 0, "doctor", "--json")
    row, numbers = json.loads(out)["findings"][5], json.loads(out)["pool_memory"]
    assert row["check"] == "Memory" and row["verdict"] == "warn"
    assert numbers == {
        "budget_mib": 11776, "held_mib": 0, "may_take_mib": 11776,
        "room_mib": 5632, "short_mib": 6144,
    }  # fmt: skip
    code, out, _ = run(installed, monkeypatch, capsys, GREW, 0, "host", "status")
    assert code == 0 and f"Memory: {SHORT}; {HINT}.\n" in out
    _, out, _ = run(installed, monkeypatch, capsys, GREW, 0, "host", "status", "--json")
    assert json.loads(out)["poolMemory"]["short_mib"] == 6144


def test_machines_that_hold_most_of_the_budget_leave_a_remainder_that_fits(
    installed, monkeypatch, capsys
):
    for argv in (["doctor"], ["host", "status"]):
        code, out, asked = run(installed, monkeypatch, capsys, GREW, 8192, *argv)
        assert code == 0 and asked == [True] and HINT not in out


@pytest.mark.parametrize("why,held,asked", [("stopped", 8192, []), ("", None, [True])])
def test_with_hostboxd_down_the_whole_budget_counts(
    installed, monkeypatch, capsys, why, held, asked
):
    down = replace(GREW, hostboxd=why)
    code, out, seen = run(installed, monkeypatch, capsys, down, held, "doctor")
    assert code == 0 and seen == asked
    assert (
        "5632 MiB is left after the headroom, under the pool's whole 11776 MiB, "
        f"as hostboxd did not say what machines hold; {HINT}"
    ) in out


@pytest.mark.parametrize("uid", ["0", "1000"])
def test_a_config_that_cannot_be_read_keeps_the_report(
    installed, monkeypatch, capsys, uid
):
    folder = installed.at("/etc/hostbox")
    folder.chmod(0)
    try:
        facts = replace(GREW, uid=uid)
        code, out, asked = run(installed, monkeypatch, capsys, facts, 0, "doctor")
    finally:
        folder.chmod(0o750)
    assert "Memory" in out and HINT not in out and asked == []
    assert code == (0 if uid == "0" else 1)


def test_a_dedicated_host_keeps_its_own_headroom(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS, Options(dedicated=True))
    for argv in (["doctor"], ["host", "status"]):
        code, out, asked = run(box, monkeypatch, capsys, INSTALLED, 0, *argv)
        assert code == 0 and HINT not in out and asked == []
