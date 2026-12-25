import socket
import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS
from test_probe import facts, write

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.checks import report
from hostbox.host.install import Options

# 12000 MiB available less 3276 of headroom gives 8704. Machines that use 1200 MiB
# take it out of MemAvailable, and the pool counts it as its own.
STOPPED = replace(FACTS, mem_available_mib=12000, guests_mib=0)
RUNNING = replace(FACTS, mem_available_mib=10800, guests_mib=1200)
SLICE = "sys/fs/cgroup/hostbox.slice"


@pytest.fixture
def closed_port():
    with socket.create_server(("127.0.0.1", 0)) as held:
        return held.getsockname()[1]


def budget_after_resize(box, f):
    seen = []
    host.resize(box, f, lambda old, new: seen.append(new) and False)
    return seen[0].mem_budget_mib


def saved_budget(machine):
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    return config["pool"]["mem_budget_mib"]


def test_machines_running_or_stopped_give_the_same_budget(box, machine, release):
    host.install(box, release, FACTS)
    assert budget_after_resize(box, STOPPED) == budget_after_resize(box, RUNNING)
    assert budget_after_resize(box, RUNNING) == 8704
    memory = report(replace(RUNNING, mem_available_mib=2000)).findings[5]
    assert memory.check == "Memory"
    assert "MemAvailable 2000 MiB plus 1200 MiB that machines use minus" in memory.said
    asked, sized = [], Options(resize=True)
    with pytest.raises(host.Refused, match="nothing is changed"):
        host.install(box, release, RUNNING, sized, resized=lambda *p: asked.append(p))
    assert saved_budget(machine) == 11776 and asked[0][1].mem_budget_mib == 8704
    host.install(box, release, RUNNING, sized, resized=lambda *_: True)
    assert saved_budget(machine) == 8704


def resized(box, monkeypatch, capsys, f, reserved):
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "probe", lambda: f)
    monkeypatch.setattr(cli, "held", lambda _: reserved)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    capsys.readouterr()
    code = main(["host", "resize"])
    out = capsys.readouterr()
    assert code == 1 and "needs --yes" in out.err and "Traceback" not in out.err
    return out.out


def test_a_budget_below_what_machines_reserve_says_both(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    out = resized(box, monkeypatch, capsys, RUNNING, 9216)
    assert "Running machines reserve 9216 MiB, more than the new 8704 MiB" in out
    assert "counts the 1200 MiB machines use now." in out
    out = resized(box, monkeypatch, capsys, RUNNING, 4096)
    assert "Running machines reserve" not in out


def test_unreadable_guest_memory_is_said_and_not_guessed(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    unread = replace(RUNNING, guests_mib=None)
    assert budget_after_resize(box, unread) == 7424  # MemAvailable alone
    out = resized(box, monkeypatch, capsys, unread, None)
    assert "could not read what machines use now" in out
    assert "hostboxd did not say what running machines reserve" in out


def test_the_probe_reads_the_slice_less_its_page_cache(tmp_path, closed_port):
    assert facts(tmp_path, closed_port).guests_mib == 0  # no slice, no guests
    write(tmp_path, f"{SLICE}/cgroup.procs", "")
    assert facts(tmp_path, closed_port).guests_mib is None
    write(tmp_path, f"{SLICE}/memory.current", f"{1000 << 20}\n")
    stat = f"anon {700 << 20}\nactive_file {100 << 20}\ninactive_file {150 << 20}\n"
    write(tmp_path, f"{SLICE}/memory.stat", stat)
    assert facts(tmp_path, closed_port).guests_mib == 750

