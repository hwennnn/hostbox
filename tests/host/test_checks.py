import re
from dataclasses import replace
from pathlib import Path

import pytest

from hostbox.cli.doctor import text
from hostbox.cli.host import noted
from hostbox.domain.capabilities import DOCKER
from hostbox.host.checks import Finding, Verdict, report
from hostbox.host.plan import VmCheck
from hostbox.host.probe import HOSTBOXD, HostFacts, probe
from hostbox.runtime.uid_claims import configured

HOSTS = (Path(__file__).parents[2] / "docs/spec/hosts.md").read_text()
READY = HostFacts(
    mem_total_mib=16384, mem_available_mib=15300, cpus=8, disk_free_gib=240,
    kvm_failed=None, virt="none", system="Linux", uid="0", arch="x86_64",
    systemd=True,
    cgroup_controllers=frozenset({"memory", "pids", "cpu", "io", "cpuset"}),
    distribution="ubuntu 24.04", docker_version="29.9.2", tailscale_running=True,
    port_holder="", install_id="", metadata_reachable=False, containers=(),
    memory_users=(), docker_denied=False, quota_mount=True, guest_uids=configured({}),
)  # fmt: skip
ROW = "hostbox:200000:10000000"


def row(facts, check):
    return next(f for f in report(facts).findings if f.check == check)


def test_every_row_of_the_hosts_table_is_checked():
    table = HOSTS.split("## What the installer checks")[1].split("\n## ")[0]
    rows = re.findall(r"^\| ([^|]+?) \|", table, re.M)[1:]
    assert [f.check for f in report(READY).findings] == rows


def test_a_socket_this_user_cannot_reach_says_nothing_of_the_engine():
    facts = replace(READY, docker_version="", docker_denied=True, uid="1000")
    found = row(facts, "Docker")
    assert found.verdict is Verdict.WARN
    assert "could not check" in found.said and "no engine" not in found.said
    assert "could not check" in row(facts, "Other workloads").said


def test_a_ready_host_has_nothing_to_say():
    found = report(READY)
    assert {f.verdict for f in found.findings} == {Verdict.OK}
    assert found.ready
    assert found.pool.max_instances == 22


@pytest.mark.parametrize(
    ("check", "change", "words"),
    [
        ("Root", {"uid": "501"}, "501"),
        ("Init system", {"systemd": False}, "systemd"),
        (
            "cgroup v2",
            {"cgroup_controllers": frozenset({"memory", "cpu"})},
            "cpuset, io, pids",
        ),
        ("Architecture", {"arch": "riscv64"}, "riscv64"),
        ("Distribution", {"distribution": "rocky 8.10"}, "--force"),
        ("Memory", {"mem_available_mib": 3500}, "3500"),
        ("Memory", {"mem_total_mib": None, "mem_available_mib": None}, "meminfo"),
        ("Disk", {"disk_free_gib": 9}, "9 GiB"),
        ("Port", {"port_holder": "nginx (pid 77)"}, "nginx (pid 77)"),
    ],
)
def test_a_stop_row_stops_the_host(check, change, words):
    finding = row(replace(READY, **change), check)
    assert finding.verdict is Verdict.STOP
    assert words in finding.said
    assert not report(replace(READY, **change)).ready


@pytest.mark.parametrize(
    ("check", "change", "verdict", "words"),
    [
        ("KVM", {"kvm_failed": VmCheck.DEVICE}, Verdict.WARN, "/dev/kvm does not open"),
        ("Docker", {"docker_version": ""}, Verdict.WARN, "installs"),
        ("Docker", {"docker_version": "28.0.4"}, Verdict.WARN, "648 ms against 124 ms"),
        ("Docker", {"docker_version": "dev"}, Verdict.WARN, "'dev', not a version"),
        ("Tailscale", {"tailscale_running": False}, Verdict.NOTE, "SSH"),
        ("Existing install", {"install_id": "0b9c"}, Verdict.NOTE, "0b9c"),
        ("Metadata service", {"metadata_reachable": True}, Verdict.NOTE, "attack 9"),
        ("Disk limit", {"quota_mount": False}, Verdict.NOTE, "not limited"),
        ("Other workloads", {"containers": ("web",)}, Verdict.NOTE, "web"),
        ("Other workloads", {"memory_users": (("pg", 900),)}, Verdict.NOTE, "pg 900"),
    ],
)
def test_a_row_that_is_not_a_stop_leaves_the_host_ready(check, change, verdict, words):
    finding = row(replace(READY, **change), check)
    assert finding.verdict is verdict
    assert words in finding.said
    assert report(replace(READY, **change)).ready


def test_engine_29_gets_no_warning():
    assert row(replace(READY, docker_version="29.0.0"), "Docker").verdict is Verdict.OK


def test_an_existing_hostboxd_may_hold_the_port():
    assert row(replace(READY, port_holder=HOSTBOXD), "Port").verdict is Verdict.OK


def test_every_supported_system_passes():
    table = HOSTS.split("## Supported systems")[1]
    for name, release in (
        ("Ubuntu 24.04", "ubuntu 24.04"),
        ("Ubuntu 22.04", "ubuntu 22.04"),
        ("Debian 12", "debian 12"),
        ("13", "debian 13"),
        ("Amazon Linux 2023", "amzn 2023"),
        ("Rocky Linux 9", "rocky 9.9"),
    ):
        assert name in table
        found = row(replace(READY, distribution=release), "Distribution")
        assert found.verdict is Verdict.OK
    assert row(replace(READY, arch="aarch64"), "Architecture").verdict is Verdict.OK


def test_a_failed_kvm_check_gives_the_statement_and_the_fix():
    facts = replace(READY, kvm_failed=VmCheck.DEVICE, virt="amazon")
    isolation = report(facts).isolation
    assert isolation["boundary"] == "shared_kernel"
    assert isolation["nested"] is True
    assert "Why not a virtual machine: /dev/kvm" in isolation["statement"]
    assert "NestedVirtualization=enabled" in row(facts, "KVM").said


def test_the_statement_claims_a_disk_limit_only_on_a_mount_that_qualifies():
    host = replace(READY, kvm_failed=VmCheck.DEVICE)
    plain = report(replace(host, quota_mount=False)).isolation["statement"]
    assert "target and not a limit" in plain and "disk hold" not in plain
    assert "disk hold" in report(host).isolation["statement"]


# A rented amd64 VPS that already runs 34 containers, with no /var/lib/hostbox.
VPS = replace(
    READY, mem_total_mib=11914, mem_available_mib=6016, cpus=6, disk_free_gib=42,
    virt="kvm", docker_version="29.1.3", tailscale_running=False, quota_mount=False,
    data_empty=True,
)  # fmt: skip


def test_a_host_with_no_hostbox_folder_is_told_the_pool_it_gets():
    found = row(VPS, "Disk limit")
    assert found.verdict is Verdict.OK
    assert "21 GiB" in found.said and "/var/lib/hostbox-pool.img" in found.said
    statement = report(replace(VPS, kvm_failed=VmCheck.DEVICE)).isolation["statement"]
    assert "disk hold" in statement
    for kept in ({"data_empty": False}, {"data_mounted": True}):
        assert row(replace(VPS, **kept), "Disk limit").verdict is Verdict.NOTE


def test_the_install_output_says_so_in_one_line(capsys):
    noted(report(replace(READY, quota_mount=False)))
    lines = capsys.readouterr().out.splitlines()
    assert [line for line in lines if "/var/lib/hostbox" in line] == lines
    assert len(lines) == 1 and lines[0].startswith("Disk limit: ")


def test_working_kvm_waits_for_the_test_microvm():
    assert report(READY).isolation is None
    assert "boots a test microVM" in row(READY, "KVM").said


NOT_ROOT = replace(
    READY, uid="501", kvm_failed=VmCheck.DEVICE, kvm_denied=True, docker_version="",
    docker_denied=True, install_denied=True,
)  # fmt: skip


def test_without_root_it_says_what_it_could_not_read_and_to_use_sudo():
    found = report(NOT_ROOT)
    kvm, existing = row(NOT_ROOT, "KVM"), row(NOT_ROOT, "Existing install")
    assert kvm.verdict is existing.verdict is Verdict.WARN
    assert "could not check" in kvm.said and "/dev/kvm" in kvm.said
    assert "virtualization" not in kvm.said
    assert "could not check" in existing.said and "/etc/hostbox" in existing.said
    assert found.isolation is None
    assert "cannot read" in found.summary and "sudo" in found.summary
    assert not found.ready


def test_a_missing_kvm_device_is_still_told_to_turn_it_on():
    facts = replace(NOT_ROOT, kvm_denied=False)
    assert "virtualization" in row(facts, "KVM").said
    assert facts.uid != "0" and report(facts).isolation is not None


def test_an_installed_host_says_so():
    found = report(replace(READY, install_id="0b9c"))
    assert found.ready
    assert "installed" in found.summary and "0b9c" in found.summary
    assert "Ready to install" not in found.summary


def test_a_busy_install_is_not_stopped_by_what_its_machines_use():
    busy = replace(READY, install_id="0b9c", mem_available_mib=3500, disk_free_gib=9)
    found = report(busy)
    assert found.ready and "installed" in found.summary
    assert row(busy, "Memory").verdict is Verdict.STOP


def test_the_disk_check_stops_where_the_self_test_would_fail():
    assert row(replace(READY, disk_free_gib=17), "Disk").verdict is Verdict.STOP
    enough = report(replace(READY, disk_free_gib=18))
    assert enough.ready and enough.pool.disk_budget_gib == 5
    assert enough.pool.max_instances == 22


def test_a_disk_too_small_says_how_much_more_to_free_and_where():
    short = replace(READY, disk_free_gib=14, disk_free_mib=15111, dedicated=True)
    where = "on the filesystem that holds /var/lib/hostbox"
    assert row(short, "Disk") == Finding("Disk", Verdict.STOP, (
        f"14.7 GiB free for /var/lib/hostbox; needs 15 GiB: free 0.3 GiB more {where}"
    ))  # fmt: skip
    shared = row(replace(short, dedicated=False), "Disk").said
    assert shared.endswith(f"needs 18 GiB: free 3.3 GiB more {where}")
    whole = replace(short, dedicated=False, disk_free_gib=17, disk_free_mib=17 << 10)
    whole = row(whole, "Disk")
    assert whole.said.endswith(f"needs 18 GiB: free 1 GiB more {where}")


def test_the_pool_shows_on_a_host_that_only_lacks_root():
    found = report(replace(READY, uid="1000"))
    assert not found.ready
    assert found.pool.mem_budget_mib == 11776


def test_a_mac_is_said_not_to_be_a_host():
    found = report(
        replace(
            READY,
            system="Darwin",
            arch="arm64",
            systemd=False,
            uid="501",
            cgroup_controllers=frozenset(),
            distribution="",
            mem_total_mib=None,
            mem_available_mib=None,
            kvm_failed=VmCheck.DEVICE,
        )  # fmt: skip
    )
    assert "Darwin is not a host" in found.summary
    assert (found.pool, found.isolation) == (None, None)


def test_an_overlapping_subuid_range_stops_the_install():
    rows = "first:100000:65536\nsecond:165536:65536\n"
    found = report(replace(READY, subuid=rows))
    guests = next(f for f in found.findings if f.check == "Guest uids")
    assert guests.verdict is Verdict.STOP and not found.ready
    assert "/etc/subuid gives second 165536 to 231071" in guests.said
    assert "first" not in guests.said
    move = "sudo sed -i 's/^second:165536:65536$/second:10200000:65536/' /etc/subuid"
    assert move in guests.said


def test_an_overlapping_subgid_range_stops_the_install():
    found = row(replace(READY, subgid="second:199999:2\n"), "Guest uids")
    assert found.verdict is Verdict.STOP
    assert "'s/^second:199999:2$/second:10200000:2/' /etc/subgid" in found.said


def test_two_ranges_to_move_are_told_to_go_to_different_places():
    rows = "one:200000:10\ntwo:300000:10\nthree:20000000:10\n"
    found = row(replace(READY, subuid=rows), "Guest uids")
    assert "/one:20000010:10/" in found.said
    assert "/two:20000020:10/" in found.said
    assert "three" not in found.said


def test_a_user_inside_the_guest_range_stops_the_install():
    passwd = "root:x:0:0::/root:/bin/sh\nservice:x:201000:201000::/:/bin/sh\n"
    found = row(replace(READY, passwd=passwd), "Guest uids")
    assert found.verdict is Verdict.STOP
    assert "service has uid 201000" in found.said
    assert "sudo usermod --uid" in found.said and "root" not in found.said


@pytest.mark.parametrize(
    "rows",
    [
        "next:10200000:65536\n",
        "before:100000:100000\n",
        "#commented:200000:10\n",
        "empty:200000:0\n",
        "empty:200001:0\n",
        "not a row\n\n",
    ],
)
def test_what_stays_outside_the_guest_range_stops_nothing(rows):
    facts = replace(READY, subuid=rows, subgid=rows, passwd="nobody:x:-2:-2::/:\n+::\n")
    assert row(facts, "Guest uids").verdict is Verdict.OK


def test_no_row_of_hostbox_holds_its_block_against_it():
    assert row(replace(READY, subuid=f"{ROW}\n"), "Guest uids").verdict is Verdict.OK
    older = row(replace(READY, subuid="hostbox:200000:65536\n"), "Guest uids")
    assert older.verdict is Verdict.OK


def test_doctor_says_whether_the_range_is_free_or_reserved():
    assert "reserves" in row(READY, "Guest uids").said
    half = row(replace(READY, subuid=f"{ROW}\n"), "Guest uids")
    assert "reserves" in half.said
    both = replace(READY, subuid=f"{ROW}\n", subgid=f"{ROW}\n")
    assert "200000 to 10199999 are reserved for hostbox" in row(both, "Guest uids").said


INSTALLED = replace(READY, install_id="0b9c", data_mounted=True, pool_gib=8)


def test_doctor_on_a_fresh_minimal_pool_judges_the_pool_and_not_the_free_space_in_it():
    found = report(replace(INSTALLED, disk_free_gib=7))
    disk = next(f for f in found.findings if f.check == "Disk")
    assert disk.verdict is Verdict.OK
    assert "8 GiB" in disk.said and "5 GiB" in disk.said and "7 GiB" in disk.said
    assert found.pool.disk_budget_gib == 5


def test_a_pool_too_full_for_one_more_default_disk_is_a_warning():
    disk = row(replace(INSTALLED, disk_free_gib=4), "Disk")
    assert disk.verdict is Verdict.WARN and "4 GiB" in disk.said


def test_a_pool_that_is_not_mounted_stops_and_still_sizes_the_pool_it_was_made_for():
    facts = replace(INSTALLED, quota_mount=False, data_mounted=False, disk_free_gib=3)
    found = report(facts)
    disk = next(f for f in found.findings if f.check == "Disk")
    assert disk.verdict is Verdict.STOP and "not mounted" in disk.said
    assert found.pool.disk_budget_gib == 5


def test_a_pool_too_small_for_a_default_disk_stops():
    disk = row(replace(INSTALLED, pool_gib=6, disk_free_gib=6), "Disk")
    assert disk.verdict is Verdict.STOP and "5 GiB" in disk.said


APPLE = replace(READY, virt="apple", apple_vm=True)
SIXTY = "This host stops every machine at its 60th microVM start"


def test_doctor_in_apples_hypervisor_says_docker_and_why():
    found = report(APPLE)
    assert found.isolation["boundary"] == "shared_kernel"
    assert "60th microVM" in found.isolation["statement"]
    kvm = row(APPLE, "KVM")
    assert kvm.verdict is Verdict.WARN
    assert SIXTY.lower() in kvm.said.lower() and "--runtime firecracker" in kvm.said
    assert "answers 12" not in kvm.said and "accept that" in kvm.said
    assert SIXTY.lower() in text(found).lower()


def test_doctor_on_a_firecracker_install_there_does_not_say_shared_kernel():
    installed = replace(APPLE, install_id="i-1", runtime="firecracker")
    found = report(installed)
    assert found.isolation["boundary"] == "vm"
    assert SIXTY in found.isolation["statement"]
    assert "shared kernel" not in text(found).lower()
    kvm = row(installed, "KVM")
    assert kvm.verdict is Verdict.WARN
    assert "runs Firecracker" in kvm.said and "So Docker" not in kvm.said
    assert (
        report(replace(installed, runtime="docker")).isolation["boundary"]
        == "shared_kernel"
    )


def test_apples_hypervisor_is_a_virtual_machine_where_systemd_does_not_know_it():
    # systemd 249, as Ubuntu 22.04 has, answers systemd-detect-virt with none there.
    unnamed = replace(APPLE, virt="none")
    for facts in (unnamed, replace(unnamed, install_id="i-1", runtime="firecracker")):
        assert report(facts).isolation["nested"] is True
    on_fc = report(replace(unnamed, install_id="i-1", runtime="firecracker"))
    assert "Guests run nested" in on_fc.isolation["statement"]


def test_a_dedicated_host_is_sized_from_its_whole_free_disk():
    facts = replace(READY, disk_free_gib=25, dedicated=True)
    assert report(facts).pool.disk_budget_gib == 15
    assert report(replace(facts, dedicated=False)).pool.disk_budget_gib == 9


@pytest.mark.parametrize("dedicated", [False, True])
def test_hostboxs_pool_gives_back_its_budget_under_either_rule(dedicated):
    facts = replace(READY, pool_gib=19, disk_free_gib=19, dedicated=dedicated)
    assert report(facts).pool.disk_budget_gib == 16


TABLE = 'table inet hostbox {\n\tchain input {\n\t\tiifname "hostbox-*" drop\n\t}\n}\n'
WALLED = replace(READY, install_id="i_1", firewall_wanted=TABLE)


@pytest.mark.parametrize(
    ("facts", "verdict", "words"),
    [
        (READY, Verdict.OK, "the installer loads it"),
        (replace(WALLED, firewall=TABLE), Verdict.OK, "as /etc/hostbox/firewall.nft"),
        (WALLED, Verdict.WARN, "is not loaded"),
        (replace(WALLED, firewall=TABLE.replace("drop", "accept")), Verdict.WARN,
         "differs from /etc/hostbox/firewall.nft"),
        (replace(WALLED, uid="1000"), Verdict.WARN, "could not check"),
        (replace(WALLED, firewall=TABLE, nat_missing="hostbox-egress-i_1"),
         Verdict.WARN, "table ip hostbox-egress-i_1 is not loaded"),
    ],
)  # fmt: skip
def test_the_firewall_row_compares_the_table_with_the_installed_file(
    facts, verdict, words
):
    found = row(facts, "Firewall")
    assert (found.verdict, words in found.said) == (verdict, True), found.said
    assert report(replace(facts, uid="0")).ready


def test_the_probe_lists_the_table_and_the_installed_file_apart(tmp_path):
    (tmp_path / "etc/hostbox").mkdir(parents=True)
    (tmp_path / "etc/hostbox/install_id").write_text("i_1")
    (tmp_path / "run/netns").mkdir(parents=True)
    (tmp_path / "run/netns/hostbox-egress-i_1").touch()
    scratch = (
        "unshare --net sh -c nft -f \"$0\" && nft list table inet hostbox "
        f"{tmp_path}/etc/hostbox/firewall.nft"
    )
    said = {"id -u": "0\n", "nft list table inet hostbox": TABLE, scratch: TABLE}
    found = probe(tmp_path, lambda argv: said.get(" ".join(argv), ""))
    assert (found.firewall, found.firewall_wanted) == (TABLE, TABLE)
    assert found.nat_missing == "hostbox-egress-i_1"


ROOTS = ("/run/hostbox/uids", 0, 0, 0o40700)
PASSWD = "root:x:0:0::/root:/bin/sh\nann:x:1000:1000::/home/ann:/bin/sh\n"


@pytest.mark.parametrize(
    ("change", "verdict", "words"),
    [
        ({"claims": None}, Verdict.OK, "no /run/hostbox"),
        ({}, Verdict.OK, "hostboxd would run as uid 0"),
        ({"install_id": "i_1", "uid": "1000"}, Verdict.OK, "would run as uid 0"),
        ({"hostboxd_uid": "1000"}, Verdict.WARN,
         "/run/hostbox/uids is owned by uid 0 with mode 0700, and hostboxd runs as "
         "uid 1000, so it cannot claim a guest uid and every create fails: run "
         "hostboxd as root, as the installed service does"),
        ({"uid": "1000"}, Verdict.WARN, "hostboxd would run as uid 1000, so it"),
        ({"uid": "1000", "claims": ("/run/hostbox/uids", 1000, 0, 0o40700)},
         Verdict.OK, "can claim guest uids in /run/hostbox/uids"),
        ({"uid": "1000", "claims": ("/run/hostbox", 0, 5, 0o40770),
          "group": "wheel:x:5:ann\n"}, Verdict.OK, "can claim"),
        ({"uid": "1000", "claims": ("/run/hostbox", 0, 5, 0o40750),
          "group": "wheel:x:5:ann\n"}, Verdict.WARN, "cannot claim"),
        ({"claims": ("/run/hostbox/uids", 0, 0, 0o100600)}, Verdict.WARN,
         "/run/hostbox/uids is not a folder"),
    ],
)  # fmt: skip
def test_the_uid_claims_row_says_whether_hostboxd_can_claim(change, verdict, words):
    facts = replace(READY, **{"claims": ROOTS, "passwd": PASSWD} | change)
    found = row(facts, "Uid claims")
    assert (found.verdict, words in found.said) == (verdict, True), found.said


def test_a_docker_slot_reserves_what_an_idle_machine_was_measured_to_cost():
    """docs/perf/docker-density: beyond its own cgroup, an idle machine costs the host
    its shim, the engine's record of it, and kernel memory, at most 6.9 MiB."""
    assert DOCKER.overhead_mib == 7
    held = report(replace(READY, mem_choice=8 * (512 + 7) - 1)).pool
    assert held.max_instances == 7
    assert report(replace(READY, mem_choice=8 * (512 + 7))).pool.max_instances == 8


@pytest.mark.parametrize(("mode", "verdict"), [
    ("", Verdict.NOTE), ("a", Verdict.NOTE), ("i", Verdict.NOTE), ("?", Verdict.NOTE),
    ("l", Verdict.OK)])
def test_needrestart_that_can_restart_hostboxd_is_said(mode, verdict):
    facts = replace(READY, needrestart=mode)
    found = row(facts, "Service restarts")
    assert found.verdict is verdict and report(facts).ready
    assert ("conf.d/hostbox.conf" in found.said) is (verdict is Verdict.NOTE)
    assert "Perl" not in found.said


def test_a_host_without_needrestart_has_nothing_to_say_of_it():
    assert row(READY, "Service restarts").said == "no needrestart"
