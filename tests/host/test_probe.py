import json
import os
import shutil
import socket
import threading
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hostbox.host.changes import others
from hostbox.host.checks import report
from hostbox.host.plan import VmCheck
from hostbox.host.probe import (
    CONTAINERS,
    HOSTBOXD,
    _needrestart,
    _uid_of,
    command,
    probe,
)

MEMINFO = "MemTotal: 16777216 kB\nMemAvailable: 15667200 kB\n"
LINUX = {
    "id -u": "0\n",
    "uname -s": "Linux\n",
    "uname -m": "x86_64\n",
    "systemd-detect-virt --vm": "amazon\n",
    "docker version --format {{.Server.Version}}": "28.0.4\n",
    " ".join(CONTAINERS): "web\t\t\t\ndb\t\t\t\n",
    "tailscale status --json": '{"Version": "1.9", "BackendState": "Running"}',
}


def shell(answers):
    return lambda argv: answers.get(" ".join(argv), "")


def write(root, path, text):
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)


@pytest.fixture
def closed_port():
    with socket.create_server(("127.0.0.1", 0)) as held:
        port = held.getsockname()[1]
    return port


@pytest.fixture
def listener():
    with socket.create_server(("127.0.0.1", 0)) as held:
        yield held.getsockname()[1]


def facts(root, closed_port, run=None, port=None):
    closed = ("127.0.0.1", closed_port)
    return probe(root, run or shell(LINUX), port or closed_port, closed)


def test_probe_reads_the_facts_the_plan_needs(tmp_path, closed_port):
    write(tmp_path, "proc/meminfo", MEMINFO)
    found = facts(tmp_path, closed_port)
    assert (found.mem_total_mib, found.mem_available_mib) == (16384, 15300)
    assert found.cpus == os.process_cpu_count()
    assert found.disk_free_gib == shutil.disk_usage(tmp_path).free // 2**30
    assert found.disk_free_mib // 1024 == found.disk_free_gib
    assert (found.kvm_failed, found.virt) == (VmCheck.DEVICE, "amazon")

    write(tmp_path, "dev/kvm", "")
    found = facts(tmp_path, closed_port, shell({}))
    assert (found.kvm_failed, found.virt) == (VmCheck.API_VERSION, "none")


ROOT_EXT4 = "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
XFS = "30 22 7:0 / {place} rw,nosuid,nodev shared:9 - xfs /dev/loop0 rw,{options}\n"
POOL = "/var/lib/hostbox"


@pytest.mark.parametrize(
    ("mounts", "qualifies"),
    [
        (ROOT_EXT4 + XFS.format(place=POOL, options="attr2,prjquota"), True),
        (ROOT_EXT4, False),
        ("", False),
        (ROOT_EXT4 + XFS.format(place=POOL, options="attr2,noquota"), False),
        (ROOT_EXT4 + XFS.format(place=POOL, options="attr2,pqnoenforce"), False),
        (ROOT_EXT4 + XFS.format(place="/var/lib", options="prjquota"), False),
        (ROOT_EXT4 + XFS.format(place=POOL + "/disks", options="prjquota"), False),
        (XFS.format(place="/", options="prjquota"), False),
        (
            XFS.format(place=POOL, options="prjquota")
            + f"31 30 8:2 / {POOL} rw - ext4 /dev/sdb rw\n",
            False,
        ),
    ],
)
def test_only_an_enforcing_xfs_mount_on_the_folder_itself_qualifies(
    tmp_path, closed_port, mounts, qualifies
):
    write(tmp_path, "proc/self/mountinfo", mounts)
    assert facts(tmp_path, closed_port).quota_mount is qualifies


@pytest.mark.parametrize(
    ("mounts", "mounted"),
    [
        (ROOT_EXT4 + XFS.format(place=POOL, options="noquota"), True),
        (ROOT_EXT4 + f"31 30 8:2 / {POOL} rw - ext4 /dev/sdb rw\n", True),
        (ROOT_EXT4 + XFS.format(place=POOL + "/disks", options="prjquota"), False),
        (ROOT_EXT4, False),
    ],
)
def test_any_mount_on_the_folder_itself_counts_as_mounted(
    tmp_path, closed_port, mounts, mounted
):
    write(tmp_path, "proc/self/mountinfo", mounts)
    assert facts(tmp_path, closed_port).data_mounted is mounted


def test_an_absent_or_empty_folder_is_where_the_installer_makes_a_pool(
    tmp_path, closed_port
):
    assert facts(tmp_path, closed_port).data_empty
    (tmp_path / "var/lib/hostbox").mkdir(parents=True)
    assert facts(tmp_path, closed_port).data_empty
    write(tmp_path, "var/lib/hostbox/hostbox.sqlite3", "")
    assert not facts(tmp_path, closed_port).data_empty


def test_probe_reads_the_rows_of_the_hosts_table(tmp_path, closed_port):
    write(tmp_path, "run/systemd/system/.keep", "")
    write(tmp_path, "sys/fs/cgroup/cgroup.controllers", "cpuset cpu io memory pids\n")
    write(tmp_path, "etc/os-release", 'NAME="Amazon"\nID="amzn"\nVERSION_ID="2023"\n')
    write(tmp_path, "etc/hostbox/install_id", "0b9c\n")
    write(tmp_path, "etc/passwd", "root:x:0:0::/root:/bin/sh\n")
    write(tmp_path, "etc/subuid", "first:100000:65536\n")
    write(tmp_path, "etc/subgid", "first:100000:1\n")
    found = facts(tmp_path, closed_port)
    assert found.passwd == "root:x:0:0::/root:/bin/sh\n"
    assert found.subuid == "first:100000:65536\n"
    assert found.subgid == "first:100000:1\n"
    assert (found.system, found.uid, found.arch) == ("Linux", "0", "x86_64")
    assert found.systemd
    assert found.cgroup_controllers == {"cpuset", "cpu", "io", "memory", "pids"}
    assert found.distribution == "amzn 2023"
    assert found.docker_version == "28.0.4"
    assert found.tailscale_running
    assert found.install_id == "0b9c"
    assert found.containers == ("web", "db")


SHIPPED = "#$nrconf{restart} = 'i';\n$nrconf{override_rc} = {\n qr(^docker) => 0,\n};\n"


@pytest.mark.skipif(not shutil.which("perl"), reason="needs perl, as needrestart does")
@pytest.mark.parametrize(("added", "mode"), [
    ("", ""), ("$nrconf{restart} = 'a';\n", "a"), ("# $nrconf{restart} = 'l';\n", ""),
    ("$nrconf{restart} = 'l';\n", "l"), ("$nrconf{restart} = 'l'; # = 'a'\n", "l"),
    ("$nrconf{override_rc}{qr(^hostboxd)} = 0;\n", ""),
    ("$nrconf{restart} = 'l';\n$nrconf{'restart'} = 'a';\n", "a"),
    ("$nrconf{restart} = 'l'; $nrconf{restart} = q(a);\n", "a"),
    ("$nrconf{restart} = 'l';\n@nrconf{'restart'} = ('a');\n", "a"),
    ("$nrconf{restart} = 'a';\nif (0) { $nrconf{restart} = 'l'; }\n", "a"),
    ("$nrconf{restart} = 'l';\n}{ not perl\n", "?"),
    ("$nrconf{restart} = $is_systemd ? 'a' : 'l';\n", "?")])
def test_probe_asks_perl_the_mode_needrestart_reads(tmp_path, added, mode):
    write(tmp_path, "needrestart.conf", SHIPPED + added)
    assert _needrestart(tmp_path / "needrestart.conf", command) == mode
    assert _needrestart(tmp_path / "none.conf", command) is None


def test_other_workloads_leave_out_this_installs_own_containers(tmp_path, closed_port):
    write(tmp_path, "etc/hostbox/install_id", "0b9c\n")
    running = [
        "hostbox-m_1f\t0b9c\t\t", "hostbox-egress-0b9c\t0b9c\t\t",
        "hostbox-copy-2a\t\t0b9c\t", "hostbox-hold-dev-ab12\t\t\tdev",
        "hostbox-disk-3c\t0b9c\t\tdisk", "web\t\t\t",
        "hostbox-m_9e\t77aa\t\t", "hostbox-copy-4d\t\t77aa\t",
    ]  # fmt: skip
    found = facts(tmp_path, closed_port, shell(LINUX | {
        " ".join(CONTAINERS): "\n".join(running) + "\n",
    }))  # fmt: skip
    assert found.containers == ("web", "hostbox-m_9e", "hostbox-copy-4d")


def test_tailscale_counts_only_when_running(tmp_path, closed_port):
    stopped = LINUX | {"tailscale status --json": '{"BackendState": "Stopped"}'}
    assert not facts(tmp_path, closed_port, shell(stopped)).tailscale_running


def test_a_bare_machine_reads_as_nothing_found(tmp_path, closed_port):
    found = facts(tmp_path, closed_port, shell({}))
    assert (found.mem_total_mib, found.mem_available_mib) == (None, None)
    assert not found.systemd
    assert found.cgroup_controllers == frozenset()
    assert found.distribution == found.docker_version == found.install_id == ""
    assert found.containers == found.memory_users == ()
    assert found.port_holder == ""
    assert not found.tailscale_running


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens anything")
def test_a_kvm_device_and_a_config_folder_this_user_cannot_open_are_denied(
    tmp_path, closed_port
):
    found = facts(tmp_path, closed_port, shell({}))
    assert not found.kvm_denied and not found.install_denied
    write(tmp_path, "dev/kvm", "")
    write(tmp_path, "etc/hostbox/install_id", "0b9c\n")
    assert not facts(tmp_path, closed_port, shell({})).install_denied
    (tmp_path / "dev/kvm").chmod(0)
    (tmp_path / "etc/hostbox").chmod(0)
    found = facts(tmp_path, closed_port, shell({}))
    (tmp_path / "etc/hostbox").chmod(0o700)
    assert found.kvm_failed is VmCheck.DEVICE and found.kvm_denied
    assert found.install_denied and found.install_id == ""


def test_a_socket_this_user_cannot_open_is_denied_and_a_missing_one_is_not(
    tmp_path, closed_port
):
    assert not facts(tmp_path, closed_port, shell({})).docker_denied
    write(tmp_path, "var/run/docker.sock", "")
    assert not facts(tmp_path, closed_port, shell({})).docker_denied
    (tmp_path / "var/run/docker.sock").chmod(0)
    assert facts(tmp_path, closed_port, shell({})).docker_denied


def test_a_missing_command_is_not_an_error(tmp_path, closed_port):
    assert probe(tmp_path, port=closed_port, metadata=("127.0.0.1", closed_port))


def test_the_metadata_row_is_one_tcp_connect(tmp_path, closed_port, listener):
    target = ("127.0.0.1", listener)
    found = probe(tmp_path, shell({}), closed_port, target)
    assert found.metadata_reachable
    assert not facts(tmp_path, closed_port).metadata_reachable


def test_the_largest_memory_users_come_first(tmp_path, closed_port):
    for pid, name, kib in ((1, "small", 2048), (2, "big", 409600), (3, "mid", 10240)):
        status = f"Name:\t{name}\nUmask:\t0022\nVmRSS:\t   {kib} kB\n"
        write(tmp_path, f"proc/{pid}/status", status)
        write(tmp_path, f"proc/{pid}/cmdline", f"{name}\0--token=fixture-secret\0")
    write(tmp_path, "proc/4/status", "Name:\tkthreadd\n")
    found = facts(tmp_path, closed_port)
    assert found.memory_users == (("big", 400), ("mid", 10), ("small", 2))
    assert "fixture-secret" not in str(asdict(report(found)))


def test_the_process_that_holds_the_port_is_named(tmp_path, closed_port, listener):
    row = f"0: 0100007F:{listener:04X} 00000000:0000 0A 0:0 0:0 0 0 0 4242 1\n"
    write(tmp_path, "proc/net/tcp", f"sl local rem st q tr re uid to inode\n{row}")
    write(tmp_path, "proc/77/comm", "nginx\n")
    (tmp_path / "proc/77/fd").mkdir()
    (tmp_path / "proc/77/fd/5").symlink_to("socket:[4242]")
    found = facts(tmp_path, closed_port, port=listener)
    assert found.port_holder == "nginx (pid 77)"


def test_a_holder_that_cannot_be_read_still_holds_the_port(
    tmp_path, closed_port, listener
):
    found = facts(tmp_path, closed_port, port=listener)
    assert found.port_holder == "an unknown process"


def holder_of(tmp_path, closed_port, code, answer):
    return probed(tmp_path, closed_port, code, answer).port_holder


def probed(tmp_path, closed_port, code, answer, ready=lambda root, port: None):
    class Healthz(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(answer).encode()
            self.send_response(code if self.path == "/healthz" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Healthz)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    ready(tmp_path, server.server_port)
    found = facts(tmp_path, closed_port, port=server.server_port)
    server.shutdown()
    server.server_close()
    return found


def test_an_existing_hostboxd_is_told_from_any_other_holder(tmp_path, closed_port):
    answer = {"service": "hostboxd", "status": "ok", "version": "0.1.0"}
    assert holder_of(tmp_path, closed_port, 200, answer) == HOSTBOXD


TCP = "  sl local rem st queues timer retrnsmt uid timeout inode\n"
LISTENS = "   0: 0100007F:{port:04X} 00000000:0000 0A 0:0 00:0 0 1000 0 5\n"
HOSTBOXD_SAYS = {"service": "hostboxd", "status": "ok", "version": "0.1.0"}


def listens(tmp_path, port):
    write(tmp_path, "proc/net/tcp", TCP + LISTENS.format(port=port))


def test_the_probe_reads_the_folder_of_uid_claims(tmp_path, closed_port):
    assert facts(tmp_path, closed_port).claims is None
    (tmp_path / "run/hostbox").mkdir(parents=True)
    assert facts(tmp_path, closed_port).claims[0] == "/run/hostbox"
    (tmp_path / "run/hostbox/uids").mkdir(mode=0o700)
    folder = os.stat(tmp_path / "run/hostbox/uids")
    assert facts(tmp_path, closed_port).claims == (
        "/run/hostbox/uids",
        folder.st_uid,
        folder.st_gid,
        folder.st_mode,
    )


def test_the_probe_reads_the_uid_hostboxd_runs_as(tmp_path, closed_port, listener):
    listens(tmp_path, listener)
    assert facts(tmp_path, closed_port, port=listener).hostboxd_uid == ""
    found = probed(tmp_path, closed_port, 200, HOSTBOXD_SAYS, listens)
    assert found.port_holder == HOSTBOXD and found.hostboxd_uid == "1000"


def test_a_listener_on_another_address_is_not_hostboxds_uid():
    def row(address, uid):
        return ["0:", f"{address}:2251", "00000000:0000", "0A", *"0" * 3, uid, "0", "9"]

    stranger, ours = row("0200007F", "0"), row("0100007F", "1000")
    assert _uid_of(HOSTBOXD, [stranger, ours]) == "1000"
    assert _uid_of(HOSTBOXD, [stranger]) == ""
    assert _uid_of(HOSTBOXD, [ours, row("00000000", "0")]) == ""


@pytest.mark.parametrize(
    ("code", "answer"),
    [
        (200, {"status": "ok", "version": "0.1.0"}),
        (503, {"status": "down", "version": "other-product"}),
        (503, {"service": "hostboxd", "status": "down", "version": "0.1.0"}),
        (200, ["service", "hostboxd"]),
    ],
)
def test_a_stranger_with_a_health_route_is_not_hostboxd(
    tmp_path, closed_port, code, answer
):
    assert holder_of(tmp_path, closed_port, code, answer) != HOSTBOXD


def test_probe_reads_the_size_of_hostboxs_own_pool(tmp_path, closed_port):
    assert facts(tmp_path, closed_port).pool_gib == 0
    write(tmp_path, "var/lib/hostbox-pool.img", "")
    os.truncate(tmp_path / "var/lib/hostbox-pool.img", 8 * 2**30)
    assert facts(tmp_path, closed_port).pool_gib == 0
    write(tmp_path, "etc/systemd/system/hostbox-pool.service", "")
    assert facts(tmp_path, closed_port).pool_gib == 8


@pytest.mark.parametrize(
    ("vendor", "product", "apple"),
    [
        ("Apple Inc.\n", "Apple Virtualization Generic Platform\n", True),
        ("QEMU\n", "Standard PC (Q35 + ICH9, 2009)\n", False),
        ("Apple Inc.\n", "Mac14,3\n", False),
        (None, None, False),
    ],
)
def test_the_probe_knows_a_guest_of_apples_hypervisor(
    tmp_path, closed_port, vendor, product, apple
):
    if vendor is not None:
        write(tmp_path, "sys/class/dmi/id/sys_vendor", vendor)
        write(tmp_path, "sys/class/dmi/id/product_name", product)
    assert facts(tmp_path, closed_port).apple_vm is apple


@pytest.mark.parametrize(
    ("config", "runtime"),
    [('runtime = "firecracker"\n', "firecracker"), ("runtime = [", ""), (None, "")],
)
def test_the_probe_reads_the_runtime_an_install_runs(
    tmp_path, closed_port, config, runtime
):
    if config is not None:
        (tmp_path / "etc/hostbox").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/hostbox/config.toml").write_text(config)
    assert facts(tmp_path, closed_port).runtime == runtime


@pytest.mark.parametrize(
    ("config", "dedicated"),
    [("[pool]\ndedicated = true\n", True), ("[pool]\nmax_instances = 1\n", False),
     ("[pool", False), ("pool = false\n", False), (None, False)],
)  # fmt: skip
def test_the_probe_reads_whether_the_install_is_dedicated(
    tmp_path, closed_port, config, dedicated
):
    if config is not None:
        (tmp_path / "etc/hostbox").mkdir(parents=True, exist_ok=True)
        (tmp_path / "etc/hostbox/config.toml").write_text(config)
    assert facts(tmp_path, closed_port).dedicated is dedicated


DEBIAN_12_TCP = TCP + (
    "   0: 00000000:0016 00000000:0000 0A 0:0 00:0 0 0 0 301\n"
    "   1: 3500007F:0035 00000000:0000 0A 0:0 00:0 0 990 0 302\n"
    "   2: 00000000:14EB 00000000:0000 0A 0:0 00:0 0 990 0 303\n"
)
DEBIAN_12_TCP6 = TCP + (
    "   0: 00000000000000000000000000000000:0016 00000000000000000000000000000000:0000"
    " 0A 0:0 00:0 0 0 0 304\n"
    "   1: 00000000000000000000000000000000:14EB 00000000000000000000000000000000:0000"
    " 0A 0:0 00:0 0 990 0 305\n"
)

RESOLVED = "/usr/lib/systemd/systemd-resolved"


@pytest.mark.parametrize(
    ("holders", "listening"),
    [
        ({303: RESOLVED, 305: "/lib/systemd/systemd-resolved"}, ()),
        ({303: "/usr/sbin/llmnrd", 305: "/usr/sbin/llmnrd"}, (5355,)),
        ({303: "/usr/bin/python3", 305: "/usr/bin/python3"}, (5355,)),  # named so
        ({303: RESOLVED}, (5355,)),
    ],
)
def test_resolveds_llmnr_listener_is_not_other_work(
    tmp_path, closed_port, holders, listening
):
    write(tmp_path, "proc/net/tcp", DEBIAN_12_TCP)
    write(tmp_path, "proc/net/tcp6", DEBIAN_12_TCP6)
    for pid, (inode, exe) in enumerate(holders.items(), start=400):
        write(tmp_path, f"proc/{pid}/comm", "systemd-resolve\n")  # any may say this
        (tmp_path / f"proc/{pid}").mkdir(exist_ok=True)
        (tmp_path / f"proc/{pid}/exe").symlink_to(exe)
        (tmp_path / f"proc/{pid}/fd").mkdir()
        (tmp_path / f"proc/{pid}/fd/12").symlink_to(f"socket:[{inode}]")
    found = facts(tmp_path, closed_port, run=shell({"id -u": "0\n"}))
    assert found.listening == listening
    said = [f"services listening on ports {port}" for port in listening]
    assert others(found) == said
