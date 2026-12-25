"""The limit hostbox.slice enforces is the one in its unit and the config, after
every run, whether or not the slice was running, and nothing outranks the unit."""

import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, LIVE, PINS, Systemd, pin, release_at

from hostbox.host import install as host
from hostbox.host.checks import Verdict, report
from hostbox.host.install import Options
from hostbox.host.plan import saved_pool
from hostbox.host.probe import probe
from hostbox.store.store import SCHEMA_VERSION

CONFIG = "etc/hostbox/config.toml"
STALE = ("MemoryMax=1180696576", "AllowedCPUs=0")


@pytest.fixture(params=[True, False], ids=["reload applies", "reload keeps"])
def machine(tmp_path, request):
    root = tmp_path / "root"
    root.mkdir()
    return Systemd(root, request.param)


def agrees(machine):
    config = tomllib.loads((machine.root / CONFIG).read_text())
    pool = saved_pool(config["pool"], config["limits"])
    memory, cpus = f"{pool.slice_memory_max_mib}M", f"0-{pool.slice_cpus - 1}"
    unit = (machine.root / "etc/systemd/system/hostbox.slice").read_text()
    assert f"MemoryMax={memory}\n" in unit and f"AllowedCPUs={cpus}\n" in unit
    assert machine.live() == (pool.slice_memory_max_mib << 20, cpus)
    assert not pinned(machine)
    return pool.mem_budget_mib


def pinned(machine):
    return [str(p) for p in PINS if (machine.root / p).exists()]


def stale(machine, folder=PINS[0]):
    """What an older release's set-property leaves, live until a reboot."""
    for setting in STALE:
        pin(machine.root, folder, setting)
    machine.realize()
    assert machine.live() == (1180696576, "0")


def test_install_resize_purge_and_install_again_enforce_the_config(
    box, machine, release
):
    host.install(box, release, FACTS)
    assert agrees(machine) == 11776
    host.resize(box, replace(FACTS, mem_available_mib=5500), lambda *_: True)
    assert agrees(machine) == 2048
    host.install(box, release, FACTS, Options(mem_mib=1024), resized=lambda *_: True)
    assert agrees(machine) == 1024
    host.uninstall(box, lambda: None, "box", purge=True, confirm="box")
    assert not pinned(machine)
    host.install(box, release, FACTS, Options(mem_mib=3072))
    assert agrees(machine) == 3072


def test_a_drop_in_an_older_release_left_goes_at_the_next_run(
    box, machine, release, tmp_path
):
    stale(machine)
    host.install(box, release, FACTS, Options(mem_mib=3072))
    assert agrees(machine) == 3072
    stale(machine)
    stale(machine, PINS[1])
    host.install(box, release, FACTS)
    assert agrees(machine) == 3072
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    stale(machine)
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION)
    assert agrees(machine) == 3072
    stale(machine)
    host.rollback(box)
    assert agrees(machine) == 3072


def test_an_uninstall_leaves_no_drop_in(box, machine, release):
    host.install(box, release, FACTS)
    stale(machine)
    stale(machine, PINS[1])
    host.uninstall(box, lambda: None, "box")
    assert not pinned(machine)


@pytest.mark.parametrize("cpus,said", [
    (None, "1126 MiB and CPUs 0"), ("2-3", "2252 MiB and CPUs 2-3"),
    ("0,2", "2252 MiB and CPUs 0,2"), ("", "2252 MiB and CPUs that cannot be read"),
])  # fmt: skip
def test_a_recovery_takes_the_unit_over_a_stale_running_slice_and_asks(
    box, machine, release, capsys, cpus, said
):
    host.install(box, release, FACTS, Options(mem_mib=2048))
    if cpus is None:
        stale(machine)
    else:
        (machine.root / LIVE / "cpuset.cpus").write_text(f"{cpus}\n")
    (machine.root / CONFIG).unlink()
    asked = []
    with pytest.raises(host.Refused, match="nothing is changed"):
        host.install(box, release, FACTS, resized=lambda *p: asked.append(p))
    err = " ".join(capsys.readouterr().err.split())
    assert "2048 MiB for machines from the MemoryMax of hostbox.slice on disk" in err
    assert f"the running hostbox.slice enforces {said}" in err
    [(now, _)] = asked
    assert now.mem_budget_mib == 2048 and not (machine.root / CONFIG).exists()
    host.install(box, release, FACTS, resized=lambda *_: True)
    assert agrees(machine) == 2048


def test_an_owners_own_drop_ins_outlive_a_resize_an_uninstall_and_a_purge(
    box, machine, release
):
    host.install(box, release, FACTS)
    pin(machine.root, PINS[0], "IOWeight=50")
    pin(machine.root, PINS[1], "CPUWeight=200")
    host.resize(box, replace(FACTS, mem_available_mib=5500), lambda *_: True)
    for purge in (False, True):
        host.install(box, release, FACTS)
        stale(machine)
        stale(machine, PINS[1])
        host.uninstall(box, lambda: None, "box", purge=purge, confirm="box")
        left = [f"{d[:3]}/{p.name}" for d in PINS for p in (machine.root / d).iterdir()]
        assert left == ["run/50-IOWeight.conf", "etc/50-CPUWeight.conf"]


@pytest.mark.parametrize("mask", ["2-3", "0,2", "0-1,4-5", "0-2", "1-7", "", "3-1"])
def test_a_running_slice_on_other_cpus_is_seen_and_healed_by_a_rerun(
    box, machine, release, mask
):
    host.install(box, release, FACTS)
    (machine.root / LIVE / "cpuset.cpus").write_text(f"{mask}\n")
    host.install(box, release, FACTS)
    assert agrees(machine) == 11776


def slice_row(machine, closed=("127.0.0.1", 9)):
    found = probe(machine.root, lambda argv: "0\n" if argv == ("id", "-u") else "",
                  closed[1], closed)  # fmt: skip
    [row] = [f for f in report(found).findings if f.check == "Slice"]
    return row.verdict, " ".join(row.said.split())


def test_doctor_names_a_slice_that_enforces_other_limits_and_the_fix(
    box, machine, release
):
    host.install(box, release, FACTS, Options(mem_mib=2048))
    assert slice_row(machine) == (
        Verdict.OK,
        "the running hostbox.slice enforces MemoryMax 2252 MiB and CPUs 0-6, as "
        "the config has them",
    )
    stale(machine)
    verdict, said = slice_row(machine)
    assert verdict is Verdict.WARN
    assert said.startswith(
        "the running hostbox.slice enforces MemoryMax 1126 MiB and CPUs 0, and the "
        "config 2252 MiB and 0-6"
    )
    drop_ins = " ".join(f"/{PINS[0]}/50-{n}.conf" for n in ("MemoryMax", "AllowedCPUs"))
    assert f"sudo rm {drop_ins} && sudo systemctl daemon-reload" in said
    assert "running the installer again" in said


@pytest.mark.parametrize("mask,verdict,cpus", [
    ("2-3", Verdict.WARN, "2-3"), ("0,2", Verdict.WARN, "0,2"),
    ("0-1,4-5", Verdict.WARN, "0-1,4-5"), ("", Verdict.WARN, "that cannot be read"),
    ("0-3,4-6", Verdict.OK, "0-3,4-6"),
])  # fmt: skip
def test_doctor_compares_the_cpus_as_sets_and_leaves_an_owners_drop_in(
    box, machine, release, mask, verdict, cpus
):
    host.install(box, release, FACTS, Options(mem_mib=2048))
    pin(machine.root, PINS[1], "CPUWeight=200")
    (machine.root / LIVE / "cpuset.cpus").write_text(f"{mask}\n")
    found, said = slice_row(machine)
    assert found is verdict and "CPUWeight" not in said
    assert said.startswith(f"the running hostbox.slice enforces MemoryMax 2252 MiB "
                           f"and CPUs {cpus}")  # fmt: skip


def test_a_cpu_list_no_kernel_writes_is_not_one():
    from hostbox.host import recall

    assert recall.cpu_set("9" * 4301) is None and recall.cpu_set("0-99999") is None
    assert recall.cpu_set("0-1,4") == frozenset({0, 1, 4})
