import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from hostbox.host.own import POOL_IMAGE, POOL_UNIT
from hostbox.host.plan import VmCheck

GET_API_VERSION = 0xAE00
PORT = 8817
METADATA = ("169.254.169.254", 80)
HOSTBOXD = "hostboxd"
DATA = "/var/lib/hostbox"
LISTEN = "0A"
APPLE_VM = ("Apple Inc.", "Apple Virtualization Generic Platform")


@dataclass(frozen=True)
class HostFacts:
    mem_total_mib: int | None
    mem_available_mib: int | None
    cpus: int
    disk_free_gib: int
    kvm_failed: VmCheck | None
    virt: str
    system: str
    uid: str
    arch: str
    systemd: bool
    cgroup_controllers: frozenset[str]
    distribution: str
    docker_version: str
    tailscale_running: bool
    port_holder: str
    install_id: str
    metadata_reachable: bool
    containers: tuple[str, ...]
    memory_users: tuple[tuple[str, int], ...]
    docker_denied: bool
    quota_mount: bool
    kvm_denied: bool = False
    install_denied: bool = False
    passwd: str = ""
    subuid: str = ""
    subgid: str = ""
    data_mounted: bool = False
    pool_gib: int = 0
    apple_vm: bool = False
    runtime: str = ""
    data_empty: bool = False


def command(argv: Sequence[str]) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def probe(
    root: Path = Path("/"),
    run: Callable[[Sequence[str]], str] = command,
    port: int = PORT,
    metadata: tuple[str, int] = METADATA,
) -> HostFacts:
    meminfo, proc = _text(root / "proc/meminfo"), root / "proc"
    docker_version = ("docker", "version", "--format", "{{.Server.Version}}")
    return HostFacts(
        mem_total_mib=_mib(meminfo, "MemTotal"),
        mem_available_mib=_mib(meminfo, "MemAvailable"),
        cpus=os.process_cpu_count() or 1,
        disk_free_gib=_free_gib(root / "var/lib/hostbox"),
        kvm_failed=_kvm_failed(root / "dev/kvm"),
        virt=run(("systemd-detect-virt", "--vm")).strip() or "none",
        system=run(("uname", "-s")).strip(),
        uid=run(("id", "-u")).strip(),
        arch=run(("uname", "-m")).strip(),
        systemd=(root / "run/systemd/system").exists(),
        cgroup_controllers=frozenset(
            _text(root / "sys/fs/cgroup/cgroup.controllers").split()
        ),
        distribution=_distribution(_text(root / "etc/os-release")),
        docker_version=run(docker_version).strip(),
        tailscale_running=bool(
            re.search(
                r'"BackendState":\s*"Running"', run(("tailscale", "status", "--json"))
            )
        ),
        port_holder=_port_holder(proc, port),
        install_id=_text(root / "etc/hostbox/install_id").strip(),
        metadata_reachable=_connects(metadata),
        containers=tuple(run(("docker", "ps", "--format", "{{.Names}}")).split()),
        memory_users=_memory_users(proc),
        docker_denied=_denied(root / "var/run/docker.sock"),
        quota_mount=limits_disks(_text(proc / "self/mountinfo")),
        kvm_denied=_denied(root / "dev/kvm"),
        install_denied=_closed(root / "etc/hostbox"),
        passwd=_text(root / "etc/passwd"),
        subuid=_text(root / "etc/subuid"),
        subgid=_text(root / "etc/subgid"),
        data_mounted=bool(_mount_at_data(_text(proc / "self/mountinfo"))),
        pool_gib=_pool_gib(root),
        apple_vm=in_apple_vm(root),
        runtime=_installed_runtime(_text(root / "etc/hostbox/config.toml")),
        data_empty=_empty(root / DATA.lstrip("/")),
    )


def _installed_runtime(config: str) -> str:
    """The runtime an install here runs, or nothing where none can be read."""
    try:
        return str(tomllib.loads(config).get("runtime", ""))
    except tomllib.TOMLDecodeError:
        return ""


def in_apple_vm(root: Path = Path("/")) -> bool:
    dmi = root / "sys/class/dmi/id"
    found = (_text(dmi / "sys_vendor"), _text(dmi / "product_name"))
    return tuple(text.strip() for text in found) == APPLE_VM


def _mount_at_data(mountinfo: str) -> list[str]:
    mounts = [line.split(" - ") for line in mountinfo.splitlines()]
    here = [after.split() for before, after in mounts if before.split()[4] == DATA]
    return here[-1] if here else []


def limits_disks(mountinfo: str) -> bool:
    """`xfs_quota` takes only a mount point, so a folder on an XFS root is not one."""
    if not (found := _mount_at_data(mountinfo)):
        return False
    kind, _, options = found
    return kind == "xfs" and "prjquota" in options.split(",")


def _empty(folder: Path) -> bool:
    """Absent or empty, which is where the installer makes its disk pool."""
    try:
        return not folder.exists() or not any(folder.iterdir())
    except OSError:
        return False


def _denied(path: Path) -> bool:
    return path.exists() and not os.access(path, os.R_OK | os.W_OK)


def _closed(folder: Path) -> bool:
    return folder.exists() and not os.access(folder, os.R_OK | os.X_OK)


def _text(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _mib(meminfo: str, field: str) -> int | None:
    found = re.search(rf"^{field}:\s+(\d+) kB$", meminfo, re.M)
    return int(found[1]) // 1024 if found else None


def _free_gib(path: Path) -> int:
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free // 2**30


def _pool_gib(root: Path) -> int:
    image = root / POOL_IMAGE.lstrip("/")
    if not (root / POOL_UNIT.lstrip("/")).exists() or not image.is_file():
        return 0
    return image.stat().st_size // 2**30


def _kvm_failed(device: Path) -> VmCheck | None:
    try:
        fd = os.open(device, os.O_RDWR)
    except OSError:
        return VmCheck.DEVICE
    try:
        return None if fcntl.ioctl(fd, GET_API_VERSION) == 12 else VmCheck.API_VERSION
    except OSError:
        return VmCheck.API_VERSION
    finally:
        os.close(fd)


def _distribution(os_release: str) -> str:
    fields = dict(re.findall(r"^(ID|VERSION_ID)=[\"']?([^\"'\n]*)", os_release, re.M))
    return f"{fields.get('ID', '')} {fields.get('VERSION_ID', '')}".strip()


def _connects(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=1).close()
    except OSError:
        return False
    return True


def _port_holder(proc: Path, port: int) -> str:
    if not _connects(("127.0.0.1", port)):
        return ""
    return HOSTBOXD if _answers_as_hostboxd(port) else _listener(proc, port)


def _answers_as_hostboxd(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{PORT}"})
        response = connection.getresponse()
        answer = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()
    return (
        response.status == 200
        and isinstance(answer, dict)
        and answer.get("service") == HOSTBOXD
    )


def _listener(proc: Path, port: int) -> str:
    rows = _text(proc / "net/tcp") + _text(proc / "net/tcp6")
    fields = [line.split() for line in rows.splitlines()]
    sockets = {
        f"socket:[{row[9]}]"
        for row in fields
        if len(row) > 9 and row[3] == LISTEN and row[1].endswith(f":{port:04X}")
    }
    for fd in proc.glob("[0-9]*/fd/*"):
        try:
            if os.readlink(fd) in sockets:
                process = fd.parents[1]
                return f"{_text(process / 'comm').strip()} (pid {process.name})"
        except OSError:
            continue
    return "an unknown process"


def _memory_users(proc: Path) -> tuple[tuple[str, int], ...]:
    pattern = re.compile(r"^Name:\s+(.+?)$.*^VmRSS:\s+(\d+) kB$", re.M | re.S)
    found = filter(None, map(pattern.search, map(_text, proc.glob("[0-9]*/status"))))
    users = [(match[1], int(match[2]) // 1024) for match in found]
    return tuple(sorted(users, key=lambda user: -user[1])[:5])
