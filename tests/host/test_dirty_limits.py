import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at

from hostbox.cli import mac
from hostbox.cli.parser import build
from hostbox.host import install as host
from hostbox.host.install import Options

PLAIN = replace(FACTS, quota_mount=False, data_mounted=False, data_empty=True)
BUSY = replace(
    PLAIN, disk_free_gib=60, containers=("db", "web"), dirty=(0, 0, 20, 10)
)  # fmt: skip
AFTER = replace(BUSY, quota_mount=True, data_mounted=True, data_empty=False)
LIMITS = "vm.dirty_bytes = 67108864\nvm.dirty_background_bytes = 16777216\n"


def files(machine) -> tuple[str, dict]:
    sysctl = (machine.root / "etc/sysctl.d/90-hostbox.conf").read_text()
    return sysctl, tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())


def heard(box, release, facts, options=None) -> str:
    seen = []
    host.install(box, release, facts, options, lambda lines: seen.extend(lines) or True)
    return "\n".join(seen)


def test_a_host_with_other_work_keeps_its_own_dirty_limits(
    box, machine, release, tmp_path
):
    said = heard(box, release, BUSY)
    assert "whether the kernel holds a machine's writes: where the writer" in said
    assert "else leaves them" in said and "--dirty-limits sets them" in said
    sysctl, config = files(machine)
    assert "vm." not in sysctl and config["pool"]["dirty_limits"] is False
    host.install(box, release, AFTER)
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), AFTER)
    assert files(machine) == (sysctl, config)


def test_the_flag_sets_them_with_their_cost_and_every_later_run_keeps_them(
    box, machine, release, tmp_path
):
    said = heard(box, release, BUSY, Options(dirty_limits=True))
    assert "vm.dirty_bytes from 20 percent of available memory to 64 MiB" in said
    assert "vm.dirty_background_bytes from 10 percent of available memory to 16" in said
    assert "14 to 33 percent fewer transactions" in said and "--no-dirty-limits" in said
    sysctl, config = files(machine)
    assert sysctl.endswith(LIMITS) and "dirty_limits" not in config["pool"]
    host.install(box, release, AFTER)
    host.resize(box, AFTER, lambda old, new: True)
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), AFTER)
    assert files(machine) == (sysctl, config)


def test_an_empty_host_has_them_and_the_owner_can_turn_them_off(
    box, machine, release, tmp_path
):
    host.install(box, release, PLAIN)
    sysctl, config = files(machine)
    assert sysctl.endswith(LIMITS) and "dirty_limits" not in config["pool"]
    host.install(box, release, AFTER, Options(dirty_limits=False))
    sysctl, config = files(machine)
    assert "vm." not in sysctl and config["pool"]["dirty_limits"] is False
    host.resize(box, AFTER, lambda old, new: True)
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), AFTER)
    assert files(machine) == (sysctl, config)


@pytest.mark.parametrize(
    ("given", "wanted", "passed"),
    [([], None, ()), (["--dirty-limits"], True, ("--dirty-limits",)),
     (["--no-dirty-limits"], False, ("--no-dirty-limits",))],
)  # fmt: skip
def test_the_command_and_a_mac_pass_the_choice_on(given, wanted, passed):
    args = build().parse_args(["host", "install", "--from", "x.tar.gz", *given])
    assert args.dirty_limits is wanted and mac.flags(args) == passed


def test_a_config_written_again_after_a_cut_keeps_them_off(
    box, machine, release, tmp_path
):
    host.install(box, release, BUSY)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, AFTER)
    before = files(machine)
    (machine.root / "etc/hostbox/config.toml").unlink()
    host.install(box, newer, AFTER)
    assert "vm." not in before[0] and files(machine) == before
