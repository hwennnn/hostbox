import os
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from hostbox.cli.parser import build
from hostbox.daemon import host_from
from hostbox.dirs import INSTALL
from hostbox.host.plan import SharedKernel, VirtualMachine, size_pool
from hostbox.host.units import MARK, render_units

POOL = size_pool(16384, 15300, 8, 200, overhead_mib=5)
FILES = render_units(POOL, SharedKernel("no kvm", "add kvm"))
SERVICE = FILES["/etc/systemd/system/hostboxd.service"]
FIRECRACKER_SERVICE = render_units(POOL, VirtualMachine())[
    "/etc/systemd/system/hostboxd.service"
]
SLICE = FILES["/etc/systemd/system/hostbox.slice"]
FIREWALL = FILES["/etc/hostbox/firewall.nft"]
SYSCTL = FILES["/etc/sysctl.d/90-hostbox.conf"]
CONFIG = FILES["/etc/hostbox/config.toml"]
PYPROJECT = Path(__file__).parents[2] / "pyproject.toml"
LAUNCH = """
import sys
import hostbox.daemon as daemon
from hostbox.cli.main import main
daemon.PORT = 0
raise SystemExit(main(sys.argv[1:]))
"""


def directives(unit):
    pairs = (line.split("=", 1) for line in unit.splitlines() if "=" in line)
    found = {}
    for name, value in pairs:
        found.setdefault(name, []).append(value)
    return found


def rules(table):
    verdicts = re.compile(r"\b(drop|accept|reject|jump|goto|queue)\s*$")
    lines = (line.strip() for line in table.splitlines())
    return [line for line in lines if verdicts.search(line) and "policy" not in line]


def test_slice_has_memory_and_cpu_caps():
    unit = directives(SLICE)
    assert unit["MemoryMax"] == [f"{POOL.slice_memory_max_mib}M"]
    assert unit["MemorySwapMax"] == ["0"]
    assert unit["AllowedCPUs"] == ["0-6"]
    assert "CPUQuota" not in unit
    assert "[Slice]" in SLICE


def rendered_argv():
    return shlex.split(directives(SERVICE)["ExecStart"][0])


def under(root):
    pairs = (line.split("=") for line in directives(SERVICE)["Environment"])
    return {name: f"{root}{path}" for name, path in pairs}


@pytest.fixture
def started(tmp_path):
    dirs = under(tmp_path)
    for path in dirs.values():
        Path(path).mkdir(parents=True)
    config = CONFIG.replace('runtime = "docker"', 'runtime = "fake"')
    (Path(dirs["HOSTBOX_CONFIG_DIR"]) / "config.toml").write_text(config)
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "unwritable")} | dirs
    process = subprocess.Popen(
        [sys.executable, "-c", LAUNCH, *rendered_argv()[1:]], env=env,
        stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    yield dirs, process.stderr.readline()
    process.terminate()
    process.wait(10)


def test_exec_start_is_the_installed_entry_point_and_the_parser_takes_it(
    monkeypatch,
):
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    command, *rest = rendered_argv()
    scripts = tomllib.loads(PYPROJECT.read_text())["project"]["scripts"]
    assert scripts[Path(command).name] == "hostbox.cli.main:main"
    assert build().parse_args(rest).run.where == "service.up"


def test_hostboxd_binds_loopback(started):
    _, said = started
    assert re.search(r"running on http://127\.0\.0\.1:\d+$", said.strip()), said


def test_the_rendered_unit_keeps_its_state_where_a_linux_install_does(
    started, tmp_path
):
    dirs, _ = started
    assert (Path(dirs["HOSTBOX_CONFIG_DIR"]) / "token").exists()
    assert (Path(dirs["HOSTBOX_DATA_DIR"]) / "hostbox.sqlite3").exists()
    assert (Path(dirs["HOSTBOX_RUN_DIR"]) / "hostboxd.pid").exists()
    assert not (tmp_path / "unwritable").exists()


def test_the_unit_and_the_client_agree_on_the_directories():
    unit = under("")
    assert Path(unit["HOSTBOX_CONFIG_DIR"]) == INSTALL.config
    assert Path(unit["HOSTBOX_DATA_DIR"]) == INSTALL.data
    assert Path(unit["HOSTBOX_RUN_DIR"]) == INSTALL.run


def writable(unit):
    return directives(unit)["ReadWritePaths"][0].split()


def test_the_unit_may_write_its_data_and_run_directories():
    assert set(writable(SERVICE)) == {str(INSTALL.data), str(INSTALL.run)}


def test_etc_hostbox_is_read_only_to_the_daemon():
    for unit in (SERVICE, FIRECRACKER_SERVICE):
        assert not any(
            INSTALL.config.is_relative_to(path) or Path(path).is_relative_to("/etc")
            for path in writable(unit)
        )


def test_the_unit_may_write_where_the_firecracker_runtime_adds_a_network():
    unit = directives(FIRECRACKER_SERVICE)
    assert "/run/netns" in writable(FIRECRACKER_SERVICE)
    assert unit["RuntimeDirectory"] == ["hostbox netns"]
    assert "/run/netns" not in writable(SERVICE)


def test_config_names_the_runtime_and_the_slice_on_docker():
    config = tomllib.loads(CONFIG)
    assert (config["runtime"], config["cgroup_parent"]) == ("docker", "hostbox.slice")


def test_config_names_the_disk_pool_only_on_a_mount_that_qualifies():
    wall = SharedKernel("no kvm", "add kvm")
    files = render_units(POOL, wall, disk_limit=True)
    config = tomllib.loads(files["/etc/hostbox/config.toml"])
    assert config["disk_pool"] == "/var/lib/hostbox"
    assert "disk_pool" not in tomllib.loads(CONFIG)


def test_config_leaves_the_slice_to_the_jailer_on_firecracker():
    files = render_units(POOL, VirtualMachine())
    config = tomllib.loads(files["/etc/hostbox/config.toml"])
    assert config["runtime"] == "firecracker"
    assert not {"cgroup_parent", "disk_pool"} & config.keys()


def test_the_daemon_reads_the_pool_the_config_renders():
    host = host_from(tomllib.loads(CONFIG))
    assert host.budget.max_instances == POOL.max_instances
    assert host.budget.mem_budget_mib == POOL.mem_budget_mib
    assert host.budget.vcpu_budget == POOL.vcpu_budget
    assert host.max_machine_mem_mib == POOL.max_machine_mem_mib
    assert host.disk_budget_gib == POOL.disk_budget_gib


def test_restart_of_hostboxd_keeps_instances():
    unit = directives(SERVICE)
    assert unit["KillMode"] == ["process"]
    assert unit["RuntimeDirectoryPreserve"] == ["yes"]
    assert "Requires" not in unit and "BindsTo" not in unit
    assert "Slice" not in unit


@pytest.mark.parametrize("service", [SERVICE, FIRECRACKER_SERVICE])
def test_a_refusal_is_not_restarted_and_a_crash_is(service):
    unit = directives(service)
    assert unit["Restart"] == ["on-failure"] and unit["RestartSec"] == ["2"]
    assert unit["RestartPreventExitStatus"] == ["78"]


def test_unit_narrows_root_as_the_spec_says():
    unit = directives(SERVICE)
    assert unit["ProtectHome"] == ["yes"]
    assert unit["ProtectSystem"] == ["strict"]
    assert unit["ReadWritePaths"] == ["/var/lib/hostbox /run/hostbox"]
    assert unit["RuntimeDirectory"] == ["hostbox"]
    assert unit["RequiresMountsFor"] == ["/var/lib/hostbox"]
    assert unit["ExecStartPre"] == ["+/usr/sbin/nft -f /etc/hostbox/firewall.nft"]


@pytest.mark.parametrize("service", [SERVICE, FIRECRACKER_SERVICE])
def test_the_unit_narrows_root(service):
    unit = directives(service)
    for name in (
        "NoNewPrivileges", "PrivateTmp", "ProtectKernelModules", "ProtectKernelLogs",
        "ProtectClock", "RestrictSUIDSGID", "LockPersonality",
    ):  # fmt: skip
        assert unit[name] == ["yes"], name
    assert unit["SystemCallArchitectures"] == ["native"]


def test_the_unit_sets_a_private_umask():
    assert directives(SERVICE)["UMask"] == ["0077"]


def test_firewall_table_drops_guest_to_host_and_link_local():
    found = rules(FIREWALL)
    assert 'iifname "hostbox-*" drop' in found
    assert 'iifname "hostbox-*" ip daddr 169.254.0.0/16 drop' in found
    assert 'iifname "hostbox-*" ct status dnat drop' in found


def test_every_firewall_rule_matches_a_guest_interface():
    found = rules(FIREWALL)
    assert len(found) == 3
    assert all(rule.startswith('iifname "hostbox-*" ') for rule in found)
    assert re.findall(r"policy (\w+);", FIREWALL) == ["accept", "accept"]


def test_firewall_file_touches_only_the_hostbox_table():
    tables = re.findall(r"^(?:delete )?table (.+?)(?: \{.*)?$", FIREWALL, re.M)
    assert set(tables) == {"inet hostbox"}
    assert "flush ruleset" not in FIREWALL


def test_sysctl_keeps_buffered_writes_under_the_io_limit():
    wanted = "vm.dirty_bytes = 67108864\nvm.dirty_background_bytes = 16777216\n"
    assert SYSCTL == f"{MARK}{wanted}"


def test_firecracker_host_opens_the_slice_controllers_to_its_jails():
    docker = directives(SERVICE)["ExecStartPre"]
    files = render_units(POOL, VirtualMachine())
    firecracker = directives(files["/etc/systemd/system/hostboxd.service"])
    assert "+memory +pids +cpu" not in " ".join(docker)
    assert "+memory +pids +cpu" in " ".join(firecracker["ExecStartPre"])


def test_a_firecracker_slice_asks_systemd_for_the_cpu_controller_it_opens():
    """systemd 252 leaves the cpu controller off for CPUAccounting alone, so on Rocky
    Linux 9 the root's subtree lacked it and the write of +cpu in the slice failed."""
    files = render_units(POOL, VirtualMachine())
    firecracker = directives(files["/etc/systemd/system/hostbox.slice"])
    assert firecracker["CPUWeight"] == ["100"]
    assert "CPUWeight" not in directives(SLICE)


DOCKER_POOL_SERVICE = render_units(POOL, SharedKernel("a", "b"), disk_limit=True)[
    "/etc/systemd/system/hostboxd.service"
]
DOCKER_CAPS = {"CAP_DAC_OVERRIDE", "CAP_FOWNER", "CAP_NET_ADMIN"}
FIRECRACKER_CAPS = DOCKER_CAPS | {
    "CAP_CHOWN", "CAP_KILL", "CAP_MKNOD", "CAP_SETGID", "CAP_SETPCAP",
    "CAP_SETUID", "CAP_SYS_ADMIN", "CAP_SYS_CHROOT", "CAP_SYS_PTRACE",
}  # fmt: skip


def one(rendered, name):
    values = directives(rendered)[name]
    assert len(values) == 1, (name, values)
    return values[0]


@pytest.mark.parametrize(
    ("rendered", "caps"),
    [
        (SERVICE, DOCKER_CAPS),
        (DOCKER_POOL_SERVICE, DOCKER_CAPS | {"CAP_SYS_ADMIN"}),
        (FIRECRACKER_SERVICE, FIRECRACKER_CAPS),
    ],
)
def test_the_unit_bounds_root_to_the_capabilities_its_runtime_uses(rendered, caps):
    assert set(one(rendered, "CapabilityBoundingSet").split()) == caps


@pytest.mark.parametrize("unit", [SERVICE, DOCKER_POOL_SERVICE, FIRECRACKER_SERVICE])
def test_the_unit_filters_syscalls_address_families_and_devices(unit):
    assert one(unit, "SystemCallFilter").split()[0] == "@system-service"
    assert one(unit, "SystemCallErrorNumber") == "EPERM"
    families = set(one(unit, "RestrictAddressFamilies").split())
    assert families == {"AF_UNIX", "AF_INET", "AF_INET6", "AF_NETLINK"}
    assert one(unit, "ProtectProc") == "invisible"
    assert one(unit, "DevicePolicy") == "closed"
    assert one(unit, "MemoryDenyWriteExecute") == "yes"
    assert one(unit, "RestrictRealtime") == "yes"
    assert directives(unit)["ExecStartPre"][0].startswith("+/usr/sbin/nft -f ")


def test_on_docker_the_unit_takes_no_namespace_device_tunable_or_cgroup():
    for rendered in (SERVICE, DOCKER_POOL_SERVICE):
        assert one(rendered, "RestrictNamespaces") == "yes"
        assert one(rendered, "ProtectKernelTunables") == "yes"
        assert one(rendered, "ProtectControlGroups") == "yes"
        assert "DeviceAllow" not in directives(rendered)
    assert one(SERVICE, "SystemCallFilter") == "@system-service"
    assert one(DOCKER_POOL_SERVICE, "SystemCallFilter") == "@system-service quotactl"


def test_on_firecracker_the_unit_gives_the_jailer_what_it_uses():
    unit = directives(FIRECRACKER_SERVICE)
    assert set(one(FIRECRACKER_SERVICE, "RestrictNamespaces").split()) == {
        "mnt", "net", "pid",
    }  # fmt: skip
    assert unit["DeviceAllow"] == ["/dev/kvm rw", "/dev/net/tun rw"]
    filters = one(FIRECRACKER_SERVICE, "SystemCallFilter").split()
    assert filters == ["@system-service", "@mount", "seccomp"]
    assert "ProtectKernelTunables" not in unit and "ProtectControlGroups" not in unit
