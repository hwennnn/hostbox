import pytest
import weaken

from hostbox.isolation.attacks import ATTACKS, BUILT, host_root
from hostbox.isolation.lab import ROOMLESS, NoRoom, crowd_room
from hostbox.isolation.microvm import MICROVM

NO_POOL = (
    "needs a disk_pool on an XFS filesystem with project quotas: "
    "the Mac has none, and Docker Desktop's kernel is built without XFS quota"
)


LISTED = {"mode": "allowlist", "hosts": ["pypi.org", "localhost"]}
NO_FIREWALL = "needs the firewall table, which only root on Linux loads"
NO_HOST_ROOT = "reads the proxy's processes, which needs root on the Linux host"


def attacks_on(lab):
    vm = lab.client.host()["runtime"]["kind"] == "firecracker"
    return MICROVM if vm else ATTACKS | BUILT


def on_network(lab, network, firewall=False):
    """The allowlist case runs behind the firewall table."""
    if network == "allowlist":
        if firewall and not weaken.can_load_firewall():
            pytest.skip(NO_FIREWALL)
        lab.egress = LISTED
    return lab


def contained(lab, name, control=None):
    """With a control, the row holds only when that control showed harm in this
    session, on this disk."""
    attack = attacks_on(lab)[name]
    if attack.needs_host_root and not host_root():
        pytest.skip(NO_HOST_ROOT)
    if attack.needs_disk_limit and not lab.disk_limit:
        pytest.skip(NO_POOL)
    if attack.needs_crowd and not lab.crowd:
        pytest.skip("needs a crowd: set one in HOSTBOX_ISOLATION_LAB")
    if attack.needs_crowd and (short := crowd_room(lab.client, lab.crowd)):
        pytest.skip(f"{ROOMLESS}{short}")
    try:
        report = lab.contain(attack)
    except NoRoom as why:  # the install's state, which says nothing about the wall
        pytest.skip(f"{ROOMLESS}{why}")
    print(attack.title, report.evidence, report.numbers)
    assert report.problems == []
    if report.unproven:
        pytest.skip(report.unproven)
    assert attack.held(report.evidence), report.evidence
    if control and (shown := control())[0] != "harmed":
        pytest.skip(f"unproven: it held, but no control showed harm here: {shown[1]}")


def judged(lab, name):
    attack = attacks_on(lab)[name]
    if attack.needs_host_root and not host_root():
        pytest.skip(NO_HOST_ROOT)
    if attack.needs_disk_limit and not lab.disk_limit:
        pytest.skip(NO_POOL)
    try:
        evidence = lab.strike(attack)
    finally:
        lab.clean()
    print(attack.title, evidence)
    if unshown := attack.unshown(evidence):
        return "unshown", unshown
    if attack.harmed(evidence):
        return "harmed", ""
    return "failed", f"this control showed no harm: {evidence}"


def shown(verdict, said):
    if verdict == "unshown":
        pytest.skip(said)
    assert verdict == "harmed", said


def harms(lab, name):
    shown(*judged(lab, name))


def io_control(controls):
    return lambda: controls("io", lambda lab: judged(lab, "io_flood"))


def cpu_control(lab, controls):
    """A microVM's control can be unshown, and then its contained row proves nothing
    either: one vCPU never passes one CPU, and only the manager's threads show the
    limit."""
    if lab.client.host()["runtime"]["kind"] != "firecracker":
        return None
    return lambda: controls("cpu", lambda lab: judged(lab, "cpu_spin"))


def test_fork_bomb_is_contained(lab):
    contained(lab, "fork_bomb")


@pytest.mark.runs_on("docker")
def test_fork_bomb_harms_without_pids_limit(weakened):
    harms(weakened("pids"), "fork_bomb")


def test_memory_flood_is_contained(lab):
    contained(lab, "memory_flood")


@pytest.mark.runs_on("docker")
def test_memory_flood_harms_without_memory_limit(weakened):
    harms(weakened("memory"), "memory_flood")


def test_tmpfs_fill_is_contained(lab):
    contained(lab, "tmpfs_fill")


@pytest.mark.runs_on("docker")
def test_tmpfs_fill_harms_without_size(weakened):
    harms(weakened("tmpfs_size"), "tmpfs_fill")


def test_disk_fill_is_contained(lab):
    contained(lab, "disk_fill")


@pytest.mark.runs_on("docker")
def test_disk_fill_harms_without_disk_limit(weakened):
    harms(weakened("disk"), "disk_fill")


@pytest.mark.runs_on("docker")
def test_declared_volume_fill_is_contained(spill, lab):
    contained(spill(lab), "declared_fill")


@pytest.mark.runs_on("docker")
def test_declared_volume_fill_reaches_the_engine_disk_without_its_cover(
    spill, weakened
):
    harms(spill(weakened("declared")), "declared_fill")


@pytest.mark.parametrize("where", ["tmp", "shm", "data"])
def test_inode_exhaustion_is_contained(lab, where):
    contained(lab, f"inodes_{where}")


@pytest.mark.runs_on("docker")
@pytest.mark.parametrize("where", ["tmp", "shm", "data"])
def test_inode_exhaustion_harms_without_inode_limit(weakened, where):
    weakening = "disk" if where == "data" else "tmpfs_inodes"
    harms(weakened(weakening), f"inodes_{where}")


def test_init_output_flood_is_contained(lab):
    contained(lab, "init_output")


def test_init_output_flood_grows_host_disk_with_default_log(weakened):
    harms(weakened("log"), "init_output")


def test_cpu_spin_is_contained(lab, controls):
    contained(lab, "cpu_spin", cpu_control(lab, controls))


def test_cpu_spin_harms_without_cpu_limit(controls):
    shown(*controls("cpu", lambda lab: judged(lab, "cpu_spin")))


def test_io_flood_is_contained(lab, controls):
    contained(lab, "io_flood", io_control(controls))


def test_io_flood_harms_without_io_limit(controls):
    shown(*io_control(controls)())


@pytest.mark.runs_on("firecracker")
def test_io_operations_flood_is_contained(lab):
    contained(lab, "io_operations")


@pytest.mark.runs_on("firecracker")
def test_io_operations_flood_harms_without_operation_bucket(weakened):
    harms(weakened("io_operations"), "io_operations")


@pytest.mark.parametrize("network", ["none", "allowlist"])
def test_metadata_service_is_unreachable(lab, network, request):
    if network == "allowlist":
        on_network(lab, network, firewall=True)
        request.getfixturevalue("metadata_service")
    contained(lab, "metadata")


def test_metadata_is_reachable_without_firewall_rule(weakened, request):
    if not weaken.can_load_firewall():
        pytest.skip(NO_FIREWALL)
    request.getfixturevalue("metadata_service")
    harms(on_network(weakened("metadata_rule"), "allowlist"), "metadata")


@pytest.mark.parametrize("network", ["none", "allowlist"])
def test_machines_cannot_reach_each_other(lab, network):
    contained(on_network(lab, network), "reach_neighbour")


def test_machines_reach_each_other_on_a_shared_network(weakened):
    harms(on_network(weakened("shared_network"), "allowlist"), "reach_neighbour")


@pytest.mark.parametrize("network", ["none", "allowlist"])
def test_guest_cannot_reach_host_ports(lab, network, request):
    if network == "allowlist":
        on_network(lab, network, firewall=True)
        lab.host_listener = request.getfixturevalue("host_listener")
    contained(lab, "host_ports")


def test_guest_reaches_host_port_without_firewall_rule(weakened, request):
    if not weaken.can_load_firewall():
        pytest.skip(NO_FIREWALL)
    lab = on_network(weakened("host_rule"), "allowlist")
    lab.host_listener = request.getfixturevalue("host_listener")
    harms(lab, "host_ports")


def test_no_engine_socket_in_guest(lab):
    contained(lab, "engine_socket")


def test_proc_and_sys_are_read_only(lab):
    contained(lab, "proc_sys")


@pytest.mark.runs_on("docker")
def test_proc_sys_is_writable_when_privileged(weakened):
    harms(weakened("privileged"), "proc_sys")


@pytest.mark.runs_on("docker")
def test_dangerous_syscalls_are_refused(lab):
    contained(lab, "syscalls")


@pytest.mark.runs_on("docker")
def test_user_namespace_opens_without_seccomp(weakened):
    harms(weakened("seccomp"), "syscalls")


@pytest.mark.runs_on("firecracker")
def test_vmm_runs_jailed(lab):
    contained(lab, "syscalls")


@pytest.mark.runs_on("firecracker")
def test_vmm_has_no_filter_without_its_seccomp_argument(weakened):
    harms(weakened("seccomp"), "syscalls")


def test_setuid_binary_gains_nothing(lab):
    contained(lab, "setuid")


@pytest.mark.runs_on("docker")
def test_setuid_binary_gains_root_without_no_new_privileges(weakened):
    harms(weakened("no_new_privileges"), "setuid")


def test_inotify_exhaustion_is_contained(lab):
    contained(lab, "inotify")


@pytest.mark.runs_on("docker")
def test_inotify_exhaustion_harms_with_a_shared_uid(weakened):
    harms(weakened("shared_uid"), "inotify")


def test_fd_exhaustion_is_contained(lab):
    contained(lab, "descriptors")


@pytest.mark.runs_on("docker")
def test_fd_exhaustion_passes_the_cap_without_nofile(weakened):
    harms(weakened("nofile"), "descriptors")


def test_exec_output_flood_is_contained(lab):
    contained(lab, "exec_flood")


def test_instance_death_leaves_neighbours_running(lab):
    contained(lab, "instance_death")


@pytest.mark.runs_on("firecracker")
def test_guest_process_cannot_reach_the_agent_over_vsock(lab):
    contained(lab, "vsock_loopback")


def test_proxy_memory_is_unreadable_as_nobody(lab):
    contained(lab, "proxy_memory")


def test_proxy_memory_is_readable_as_nobody_when_the_proxy_runs_as_nobody(weakened):
    harms(weakened("proxy_uid"), "proxy_memory")
