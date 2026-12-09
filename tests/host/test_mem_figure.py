import re
import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, recovered, release_at

from hostbox.cli import host as cli
from hostbox.cli import mac
from hostbox.cli.parser import build
from hostbox.host import install as host
from hostbox.host.changes import taken_from_others
from hostbox.host.install import Options
from hostbox.host.plan import Refused, pool_line, size_pool
from hostbox.host.recall import written

BUSY = replace(
    FACTS, quota_mount=False, data_mounted=False, data_empty=True, disk_free_gib=60,
    containers=("db", "web"), dirty=(0, 0, 20, 10),
)  # fmt: skip
AFTER = replace(BUSY, quota_mount=True, data_mounted=True, data_empty=False)
# The rule leaves 2224 MiB here, under 4096; the 1024 MiB a chosen figure keeps
# for the host leaves 4476.
TIGHT = replace(AFTER, mem_available_mib=5500)


def pool(machine) -> dict:
    return tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())["pool"]


def heard(box, release, facts, options=None) -> str:
    seen = []
    host.install(box, release, facts, options, lambda lines: seen.extend(lines) or True)
    return "\n".join(seen)


def test_the_owner_sets_what_machines_may_use_and_the_host_keeps_1024_mib():
    chosen = size_pool(16384, 15300, 8, 240, overhead_mib=0, mem_mib=4096)
    assert (chosen.mem_budget_mib, chosen.max_instances) == (4096, 8)
    assert (chosen.headroom_mib, chosen.slice_memory_max_mib) == (1024, 4505)
    assert "4096 MiB of memory, set by --pool-mem-mib," in pool_line(chosen)
    for mib in (256, 14336):
        with pytest.raises(Refused, match="give --pool-mem-mib 512 to 14080"):
            size_pool(16384, 15300, 8, 240, overhead_mib=0, mem_mib=mib)


def test_the_list_says_how_the_figure_was_chosen(box, machine, release):
    said = heard(box, release, BUSY)
    assert (
        "Lets machines use up to 11776 MiB of memory, 12953 MiB with what runs them: "
        "the 15300 MiB available now less a headroom of 3276 MiB, the larger of 1024 "
        "MiB and a fifth of the 16384 MiB here, rounded down to 256; --pool-mem-mib "
        "sets it."
    ) in said
    assert "mem_mib" not in pool(machine)


def test_a_chosen_figure_is_recorded_admitted_and_kept(
    box, machine, release, tmp_path
):
    said = heard(box, release, BUSY, Options(mem_mib=4096))
    assert "4096 MiB of memory, 4505 MiB with what runs them, as --pool-mem-mib" in said
    saved = pool(machine)
    assert (saved["mem_mib"], saved["mem_budget_mib"], saved["max_instances"]) == (
        4096, 4096, 7
    )
    now = host.pool_memory(box, TIGHT, lambda: None)
    assert (now.room_mib, now.short_mib) == (4352, 0)
    line = host.saved_pool_line(box, AFTER)
    assert "4096 MiB of memory, set by --pool-mem-mib" in line
    host.install(box, release, AFTER)
    host.resize(box, AFTER, lambda old, new: True)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, AFTER)
    assert (pool(machine)["mem_budget_mib"], pool(machine)["mem_mib"]) == (4096, 4096)
    (machine.root / "etc/hostbox/config.toml").unlink()
    host.install(box, newer, AFTER)
    assert (pool(machine)["mem_budget_mib"], pool(machine)["mem_mib"]) == (4096, 4096)


def test_a_rerun_with_the_flag_sizes_again_and_an_upgrade_refuses_it(
    box, machine, release, tmp_path
):
    host.install(box, release, BUSY)
    assert pool(machine)["mem_budget_mib"] == 11776
    host.install(box, release, AFTER, Options(mem_mib=2048))
    assert (pool(machine)["mem_budget_mib"], pool(machine)["mem_mib"]) == (2048, 2048)
    with pytest.raises(Refused, match="Memory: 20000 MiB for machines, from --pool-"):
        host.install(box, release, AFTER, Options(mem_mib=20000))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    with pytest.raises(Refused, match="an upgrade keeps the pool"):
        host.install(box, newer, AFTER, Options(mem_mib=4096))
    assert pool(machine)["mem_budget_mib"] == 2048


def test_the_command_and_a_mac_pass_the_figure_on():
    args = build().parse_args(["host", "install", "--from", "x.tar.gz"])
    assert args.pool_mem_mib is None and "--pool-mem-mib" not in mac.flags(args)
    given = ["host", "install", "--from", "x", "--yes", "--pool-mem-mib", "4096"]
    args = build().parse_args(given)
    assert args.pool_mem_mib == 4096 and mac.flags(args)[-2:] == tuple(given[-2:])
    assert "--yes" in mac.flags(args)


@pytest.mark.parametrize("figure", [512, 1024, 4096, 12000])
def test_the_figure_is_held_to_what_is_available_on_every_host(figure):
    for available in range(0, 20000, 61):
        most = (available - 1024) // 256 * 256
        if 512 <= figure <= most:
            sized = size_pool(16384, available, 8, 240, overhead_mib=0, mem_mib=figure)
            assert sized.mem_budget_mib == figure
            continue
        with pytest.raises(Refused, match=f"{figure} MiB for machines") as refusal:
            size_pool(16384, available, 8, 240, overhead_mib=0, mem_mib=figure)
        assert not re.search(r"-\d", str(refusal.value))


def lowered(box, monkeypatch, capsys, yes):
    monkeypatch.setattr(cli, "held", lambda _: 3000)
    asked = cli.resize_confirmed(box, AFTER, yes)
    capsys.readouterr()
    return asked


def test_lowering_the_figure_under_what_machines_hold_asks_as_a_resize_does(
    box, machine, release, monkeypatch, capsys
):
    heard(box, release, BUSY, Options(mem_mib=4096))
    before = (machine.root / "etc/hostbox/config.toml").read_text()
    asked = lowered(box, monkeypatch, capsys, yes=False)
    with pytest.raises(Refused, match="nothing is changed"):
        host.install(box, release, AFTER, Options(mem_mib=519), resized=asked)
    out = capsys.readouterr()
    assert "Running machines reserve 3000 MiB, more than the new 519 MiB" in out.out
    assert "the kernel ends processes in them" in out.out
    assert "needs --yes" in out.err
    assert (machine.root / "etc/hostbox/config.toml").read_text() == before
    monkeypatch.setattr(cli, "held", lambda _: 5000)
    assert not host.resize(box, AFTER, cli.resize_confirmed(box, AFTER, False))
    assert "Running machines reserve 5000 MiB, more than the new 4096" in (
        capsys.readouterr().out
    )
    asked = lowered(box, monkeypatch, capsys, yes=True)
    host.install(box, release, AFTER, Options(mem_mib=519), resized=asked)
    assert "Running machines reserve 3000 MiB" in capsys.readouterr().out
    assert pool(machine)["mem_budget_mib"] == 519


def test_the_list_says_what_a_figure_takes_from_other_work(
    box, machine, release, monkeypatch, capsys
):
    over = (
        "The figure is held to a headroom of 1024 MiB, not the 3276 MiB the rule keeps "
        "for other work here; 13056 MiB is 1280 MiB above the rule's 11776 MiB, so the "
        "host's other work has 1280 MiB less than the rule leaves it."
    )
    assert over in heard(box, release, BUSY, Options(mem_mib=13056))
    within = size_pool(16384, 15300, 8, 240, overhead_mib=0, mem_mib=4096)
    assert taken_from_others(BUSY, within) == over.split(";")[0] + "."
    assert taken_from_others(replace(BUSY, dedicated=True), within) == ""
    monkeypatch.setattr(cli, "held", lambda _: 0)
    capsys.readouterr()
    above = size_pool(16384, 15300, 8, 240, overhead_mib=0, mem_mib=13056)
    assert cli.resize_confirmed(box, AFTER, True)(above, above)
    assert over in capsys.readouterr().out


def test_a_recovery_keeps_the_budget_the_slice_applies_and_asks_nothing(
    box, machine, release, tmp_path, capsys
):
    heard(box, release, BUSY, Options(mem_mib=519))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, AFTER)
    host.install(box, newer, AFTER, Options(mem_mib=4096), resized=lambda *_: True)
    asked, err = recovered(box, machine, newer, capsys, AFTER)
    assert not asked and pool(machine)["mem_budget_mib"] == 4096
    assert "mem_mib" not in pool(machine)
    assert "4096 MiB for machines from the MemoryMax of hostbox.slice on disk" in err
    assert "whether --pool-mem-mib chose it is not known" in err
    unit = machine.root / "etc/systemd/system/hostbox.slice"
    unit.write_text(re.sub(r"MemoryMax=\d+M", "MemoryMax=570M", unit.read_text()))
    asked, err = recovered(box, machine, newer, capsys, AFTER)
    saved = pool(machine)
    assert not asked and saved["mem_budget_mib"] == 519 == saved["mem_mib"]
    assert "519 MiB for machines from the MemoryMax of hostbox.slice on disk" in err
    assert "--pool-mem-mib chose it, as the upgrade from 0.1.0 records" in err


def test_with_no_backup_the_slice_keeps_the_figure_but_not_that_it_was_chosen(
    box, machine, release, capsys
):
    heard(box, release, BUSY, Options(mem_mib=4096))
    asked, err = recovered(box, machine, release, capsys, TIGHT)
    assert not asked and pool(machine)["mem_budget_mib"] == 4096
    assert "mem_mib" not in pool(machine) and "chose it is not known" in err



def test_an_upgrade_after_a_recovery_keeps_the_figure_only_where_the_slice_holds_it(
    box, machine, release, tmp_path, capsys
):
    heard(box, release, BUSY, Options(mem_mib=519))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, AFTER)
    third = release_at(tmp_path / "third", "0.3.0", "cccccccccccc")
    asked, err = recovered(box, machine, third, capsys, AFTER)
    assert not asked and host.installed_version(box) == "0.3.0"
    assert pool(machine)["mem_budget_mib"] == 519 == pool(machine)["mem_mib"]
    assert "--pool-mem-mib chose it, as the upgrade from 0.1.0 records" in err
    host.install(box, third, AFTER, Options(mem_mib=4096), resized=lambda *_: True)
    fourth = release_at(tmp_path / "fourth", "0.4.0", "dddddddddddd")
    asked, err = recovered(box, machine, fourth, capsys, AFTER)
    assert not asked and host.installed_version(box) == "0.4.0"
    assert pool(machine)["mem_budget_mib"] == 4096 and "mem_mib" not in pool(machine)
    assert "whether --pool-mem-mib chose it is not known" in err


def test_a_figure_given_during_a_recovery_is_the_one_written(box, machine, release):
    heard(box, release, BUSY, Options(mem_mib=519))
    stale = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    chosen = size_pool(16384, 15300, 8, 240, overhead_mib=0, mem_mib=2048)
    assert tomllib.loads(written(stale, chosen))["pool"]["mem_mib"] == 2048
    computed = size_pool(16384, 15300, 8, 240, overhead_mib=0)
    assert "mem_mib" not in tomllib.loads(written(stale, computed))["pool"]
    (machine.root / "etc/hostbox/config.toml").unlink()
    seen = []
    host.install(
        box, release, AFTER, Options(mem_mib=2048),
        resized=lambda now, new: seen.append((now.mem_chosen, new.mem_chosen)) or True,
    )  # fmt: skip
    assert seen == [(False, True)]
    assert pool(machine)["mem_budget_mib"] == 2048 == pool(machine)["mem_mib"]
