import io
import os
import pty
import re
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, tree, vm_release_at

from hostbox.cli.host import agreed, tty
from hostbox.host import boot
from hostbox.host import install as host
from hostbox.host.install import Options
from hostbox.host.plan import Refused
from hostbox.host.probe import probe

PLAIN = replace(FACTS, quota_mount=False, data_mounted=False, data_empty=True)
BUSY = replace(
    PLAIN, disk_free_gib=60, containers=("db", "web"), listening=(80, 443),
    swap_total_mib=4096, swap_used_mib=1024, dirty=(0, 0, 20, 10),
)  # fmt: skip
AFTER = replace(BUSY, quota_mount=True, data_mounted=True, data_empty=False)


def never(lines):
    raise AssertionError(lines)


def refused(box, machine, release, facts, options=None):
    seen = []
    with pytest.raises(Refused, match="nothing is changed"):
        host.install(box, release, facts, options, lambda ls: seen.extend(ls))
    assert machine.changing() == [] and tree(machine.root) == {}
    return "\n".join(seen)


def test_a_busy_docker_host_hears_each_change_and_a_no_changes_nothing(
    box, machine, release
):
    said = refused(box, machine, release, BUSY)
    for line in (
        "2 running containers: db, web; services listening on ports 80 and 443; 1024",
        "the user hostbox, and the services hostboxd, hostbox.slice, and "
        "hostbox-pool.service",
        "Takes 30 GiB of the 60 GiB free",
        "/var/lib/hostbox-pool.img",
        "30 GiB stays free for everything else",
        "vm.dirty_bytes from 20 percent of available memory to 64 MiB",
        "vm.dirty_background_bytes from 10 percent of available memory to 16 MiB",
        "uids and gids 200000 to 10199999",
        "no account's range moves",
        "1024 of 4096 MiB of swap",
        "nftables table hostbox",
    ):
        assert line in said
    assert "DOCKER-USER" not in said and "forwarding" not in said
    # The pool's own number first, as the Pool line prints it, then the slice's cap.
    budget, cap = re.search(
        r"use up to (\d+) MiB of memory, (\d+) MiB with", said
    ).groups()
    assert int(budget) % 256 == 0 and int(budget) < int(cap)


def test_a_busy_firecracker_host_hears_of_its_route_out(
    box, machine, tmp_path, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    facts = replace(
        BUSY, docker_version="", ip_forward=False, nftables_flushes=True,
        dirty=(64 * 2**20, 16 * 2**20, 20, 10),
    )  # fmt: skip
    said = refused(box, machine, vm_release_at(tmp_path / "vm"), facts)
    for line in ("DOCKER-USER chain", "net.ipv4.ip_forward", "nftables.service is"):
        assert line in said
    assert "dirty" not in said and "docker.io" not in said


class Terminal(io.StringIO):
    def __init__(self, answer):
        super().__init__()
        self.readline, self.close = lambda: answer, lambda: None


def test_off_a_terminal_it_stops_and_names_the_flag(capsys):
    assert not agreed(False, lambda: None)(["one change"])
    out, err = capsys.readouterr()
    assert "one change" in out and "--yes" in err


@pytest.mark.parametrize(("answer", "goes_on"), [("y\n", True), ("\n", False)])
def test_a_terminal_is_asked_once(answer, goes_on, capsys):
    terminal = Terminal(answer)
    assert agreed(False, lambda: terminal)(["one change"]) is goes_on
    assert terminal.getvalue() == "Continue? [y/N] "


def test_yes_goes_on_and_the_list_comes_before_the_first_change(
    box, machine, release, capsys
):
    def yes(lines):
        assert machine.changing() == [] and tree(machine.root) == {}
        return agreed(True, never)(lines)

    host.install(box, release, BUSY, confirm=yes)
    assert machine.running and "- Takes" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("facts", "dedicated"), [(PLAIN, False), (BUSY, True)],
    ids=["empty", "dedicated, as the Mac always passes"],
)  # fmt: skip
def test_an_empty_or_dedicated_host_is_not_asked(box, release, facts, dedicated):
    host.install(box, release, facts, Options(dedicated=dedicated), confirm=never)


def test_a_rerun_and_an_upgrade_are_not_asked(box, machine, release, tmp_path):
    host.install(box, release, BUSY, confirm=lambda lines: True)
    host.install(box, release, AFTER, confirm=never)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.install(box, newer, AFTER, confirm=never)


def test_the_probe_reads_swap_listeners_and_the_dirty_limits(tmp_path):
    files = {
        "proc/meminfo": "SwapTotal: 4194304 kB\nSwapFree: 3145728 kB\n",
        "proc/net/tcp": "sl local rem st\n0: 00000000:0016 0 0A\n1: 0100007F:1538 0 0A"
        "\n2: 0140640A:0050 0 0A\n3: 0100007F:98C3 0 0A\n4: 00000000:01BB 0 01\n",
        "proc/sys/vm/dirty_bytes": "0", "proc/sys/vm/dirty_background_bytes": "0",
        "proc/sys/vm/dirty_ratio": "20", "proc/sys/vm/dirty_background_ratio": "10",
        "proc/sys/net/ipv4/ip_forward": "0\n", "etc/nftables.conf": "flush ruleset\n",
    }  # fmt: skip
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    enabled = {"systemctl is-enabled nftables.service": "enabled\n"}
    found = probe(tmp_path, lambda argv: enabled.get(" ".join(argv), ""))
    assert (found.swap_total_mib, found.swap_used_mib, found.listening) == (
        4096, 1024, (80, 5432),
    )  # fmt: skip
    assert found.dirty == (0, 0, 20, 10) and not found.ip_forward
    assert found.nftables_flushes


def test_a_real_terminal_is_asked_and_answers():
    ours, theirs = pty.openpty()
    try:
        os.write(ours, b"y\n")
        confirm = agreed(False, lambda: tty(os.ttyname(theirs)))
        assert confirm(["one change"]) is True
        assert b"Continue? [y/N] " in os.read(ours, 1024)
    finally:
        os.close(ours), os.close(theirs)
