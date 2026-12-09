import json
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, tree, vm_release_at

from hostbox.cli.host import noted
from hostbox.host import boot
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.checks import report
from hostbox.host.install import Options
from hostbox.host.plan import Refused
from hostbox.host.release import sha256

NO_KERNEL = "the release has no kernel at templates/vmlinux-6.1.188"
BARE = replace(FACTS, docker_version="", quota_mount=False, data_mounted=False)


@pytest.fixture
def vm_release(tmp_path):
    return vm_release_at(tmp_path / "vm-release")


def config(machine):
    return tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())


def test_a_kvm_host_whose_test_vm_boots_gets_firecracker(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    done = host.install(box, vm_release, BARE)
    found, root = config(machine), machine.root
    assert found["runtime"] == "firecracker" and "cgroup_parent" not in found
    assert found["isolation"]["boundary"] == "vm"
    assert done.statement.startswith("Isolation: virtual machine.")
    for name in ("firecracker", "jailer"):
        binary = root / "opt/hostbox/0.1.0/bin" / name
        assert binary.read_bytes() == name.encode() and binary.stat().st_mode & 0o111
    templates = root / "var/lib/hostbox/templates"
    assert (templates / "vmlinux-6.1.188").read_bytes() == b"kernel"
    hexdigest = sha256(vm_release.folder / "templates/base.ext4")
    rootfs = templates / f"base-{hexdigest}.ext4"
    assert rootfs.read_bytes() == b"rootfs"
    assert not [call for call in machine.calls if "docker" in call[0] + call[-1]]
    unit = (root / "etc/systemd/system/hostbox-pool.service").read_text()
    assert "mount -o prjquota,nosuid " in unit and "nodev" not in unit
    before = tree(root)
    host.install(box, vm_release, replace(FACTS, docker_version=""))
    assert tree(root) == before


def test_a_failed_boot_check_falls_back_to_docker_and_says_why(
    box, machine, vm_release, monkeypatch, capsys
):
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    done = host.install(box, vm_release, FACTS)
    assert config(machine)["runtime"] == "docker"
    assert "a test microVM did not answer one exec" in done.statement
    assert NO_KERNEL in capsys.readouterr().out


def test_require_vm_stops_where_the_boot_check_fails(
    box, machine, vm_release, monkeypatch, capsys
):
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    with pytest.raises(Refused, match="test microVM did not answer"):
        host.install(box, vm_release, FACTS, Options(require_vm=True))
    assert NO_KERNEL in capsys.readouterr().out
    assert tree(machine.root) == {}


def test_the_boot_check_names_a_missing_file_before_it_boots(vm_release):
    (vm_release.folder / "templates/vmlinux-6.1.188").unlink()
    assert boot.failure(vm_release) == NO_KERNEL


def test_the_boot_check_names_a_file_the_manifest_does_not_match(vm_release):
    (vm_release.folder / "bin/jailer").write_bytes(b"theirs")
    assert boot.failure(vm_release) == "bin/jailer does not match the release manifest"


def test_an_upgrade_keeps_the_runtime_it_found(box, machine, release, tmp_path):
    host.install(box, release, FACTS)
    newer = vm_release_at(tmp_path / "newer", version="0.2.0")
    done = host.install(box, newer, FACTS)
    assert config(machine)["runtime"] == "docker"
    assert "keeps its machines" in done.statement


def without_docker(machine):
    def run(argv):
        if str(argv[0]) == "docker":
            raise Failed("docker: executable not found")
        return machine(argv)

    return run


def test_purge_of_a_firecracker_install_needs_no_docker(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, BARE)
    bare = replace(box, run=without_docker(machine))
    assert host.uninstall(bare, lambda: None, "host", True, "host") == []
    for gone in ("var/lib/hostbox", "etc/hostbox", "var/lib/hostbox-pool.img"):
        assert not (machine.root / gone).exists()


@pytest.mark.parametrize("mode", [0o644, 0o755])
def test_a_firecracker_that_cannot_start_is_a_failed_boot_check(
    box, machine, vm_release, mode, capsys
):
    (vm_release.folder / "bin/firecracker").chmod(mode)
    assert boot.failure(vm_release).startswith("firecracker did not start: ")
    host.install(box, vm_release, FACTS)
    assert config(machine)["runtime"] == "docker"
    assert "microVM failed: firecracker did not start" in capsys.readouterr().out


def add_machine(machine):
    path = machine.root / "var/lib/hostbox/hostbox.sqlite3"
    with closing(sqlite3.connect(path)) as database, database:
        database.execute("DROP TABLE machines")
        database.execute("CREATE TABLE machines (template_id, template_version, state)")
        database.execute("INSERT INTO machines VALUES ('base', 'aaaa', 'stopped')")


def test_a_rerun_keeps_docker_while_the_host_has_machines(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    host.install(box, vm_release, replace(BARE, docker_version="29.1.0"))
    add_machine(machine)
    monkeypatch.setattr(boot, "failure", lambda release: None)
    done = host.install(box, vm_release, FACTS)
    assert config(machine)["runtime"] == "docker"
    assert "an upgrade keeps its machines there" in done.statement
    with pytest.raises(Refused, match="keeps this host on Docker"):
        host.install(box, vm_release, FACTS, Options(require_vm=True))


def test_a_rerun_that_moves_the_runtime_remounts_the_pool(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    host.install(box, vm_release, replace(BARE, docker_version="29.1.0"))
    info, data = machine.root / "proc/self/mountinfo", str(box.at("/var/lib/hostbox"))
    assert " rw,nosuid,nodev " in info.read_text()
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, FACTS)
    assert config(machine)["runtime"] == "firecracker"
    assert ("mount", "-o", "remount,dev", data) in machine.calls
    assert " rw,nosuid " in info.read_text()
    host.install(box, vm_release, FACTS, Options(runtime="docker"))
    assert config(machine)["runtime"] == "docker"
    assert " rw,nosuid,nodev " in info.read_text()


def test_a_rerun_that_cannot_remount_the_pool_refuses_and_keeps_its_runtime(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    host.install(box, vm_release, replace(BARE, docker_version="29.1.0"))
    monkeypatch.setattr(boot, "failure", lambda release: None)

    def stuck(argv):
        if tuple(argv[:2]) == ("mount", "-o"):
            raise Failed("mount: permission denied")
        return machine(argv)

    with pytest.raises(Refused, match="remount,dev failed: mount: permission denied"):
        host.install(replace(box, run=stuck), vm_release, FACTS)
    assert config(machine)["runtime"] == "docker"


def test_an_upgrade_checks_each_vm_file_against_the_manifest(
    box, machine, vm_release, monkeypatch, tmp_path
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, BARE)
    newer = vm_release_at(tmp_path / "newer", version="0.2.0", rootfs=b"newer")
    (newer.folder / "templates/base.ext4").write_bytes(b"not the rootfs")
    with pytest.raises(Refused, match="base.ext4 does not match the release manifest"):
        host.install(box, newer, FACTS)
    assert config(machine)["runtime"] == "firecracker"
    assert not list((machine.root / "var/lib/hostbox/templates").glob(".*.new"))


def test_a_rerun_of_a_firecracker_install_never_falls_back_to_docker(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, BARE)
    before = tree(machine.root)
    monkeypatch.setattr(boot, "failure", lambda release: NO_KERNEL)
    for options in (Options(), Options(runtime="firecracker")):
        with pytest.raises(Refused, match=f"Firecracker.*microVM failed: {NO_KERNEL}"):
            host.install(box, vm_release, FACTS, options)
        assert tree(machine.root) == before
    host.install(box, vm_release, FACTS, Options(runtime="docker"))
    assert config(machine)["runtime"] == "docker"


@pytest.mark.parametrize(
    ("version", "why"),
    [
        ("0.1.0", "a different build of 0.1.0 is already unpacked"),
        ("0.2.0", "runs Firecracker, and this release carries no"),
    ],
)
def test_a_rerun_of_a_firecracker_install_needs_a_release_with_firecracker(
    box, machine, vm_release, tmp_path, monkeypatch, version, why
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, BARE)
    with pytest.raises(Refused, match=why):
        host.install(box, release_at(tmp_path / "bare", version), FACTS)
    assert config(machine)["runtime"] == "firecracker"


def test_the_boot_check_shows_what_firecracker_printed_when_it_does_not_answer(
    vm_release, monkeypatch
):
    binary = vm_release.folder / "bin/firecracker"
    binary.write_text("#!/bin/sh\necho 'KVM object: busy'\nexec sleep 30\n")
    binary.chmod(0o755)
    manifest = json.loads((vm_release.folder / "manifest.json").read_text())
    manifest["vm"]["firecracker"]["sha256"] = sha256(binary)
    (vm_release.folder / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(boot, "SECONDS", 3)  # time for a loaded host to start sh
    why = boot.failure(replace(vm_release, vm=manifest["vm"]))
    assert why == "it did not answer one exec within 3 seconds / KVM object: busy"


APPLE = replace(BARE, virt="apple", apple_vm=True)
SIXTY = "This host stops every machine at its 60th microVM start"


def no_boot(release):
    raise AssertionError("a test microVM counts toward the 60")


def test_a_guest_of_apples_hypervisor_gets_docker_without_a_test_boot(
    box, machine, vm_release, monkeypatch
):
    monkeypatch.setattr(boot, "failure", no_boot)
    done = host.install(box, vm_release, APPLE)
    assert config(machine)["runtime"] == "docker"
    assert "Why not a virtual machine: Apple's hypervisor" in done.statement


def test_require_vm_stops_in_apples_hypervisor(box, machine, vm_release, monkeypatch):
    monkeypatch.setattr(boot, "failure", no_boot)
    with pytest.raises(Refused, match="Apple's hypervisor stops this virtual machine"):
        host.install(box, vm_release, APPLE, Options(require_vm=True))
    assert tree(machine.root) == {}


def test_firecracker_by_flag_there_says_it_stops_at_the_60th_and_stays(
    box, machine, vm_release, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    done = host.install(box, vm_release, APPLE, Options(runtime="firecracker"))
    assert config(machine)["runtime"] == "firecracker"
    assert SIXTY in done.statement
    assert SIXTY in config(machine)["isolation"]["statement"]
    noted(report(done.facts))
    out = capsys.readouterr().out
    assert SIXTY.lower() in out.lower() and "So Docker" not in out
    newer = vm_release_at(tmp_path / "newer", version="0.2.0")
    for release in (vm_release, newer):
        done = host.install(box, release, replace(APPLE, quota_mount=True))
        assert config(machine)["runtime"] == "firecracker"
        assert SIXTY in done.statement


def test_a_firecracker_upgrade_asks_docker_nothing(
    box, machine, vm_release, tmp_path, monkeypatch
):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release, APPLE, Options(runtime="firecracker"))
    machine.calls.clear()
    newer = vm_release_at(tmp_path / "newer", version="0.2.0")
    unanswered = replace(APPLE, quota_mount=True, docker_version="")
    host.install(box, newer, unanswered)
    assert not [call for call in machine.calls if call[:1] == ("docker",)]
