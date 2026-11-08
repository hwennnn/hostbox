import asyncio
import os
import re
import secrets
import socket
import sys
import tomllib
from pathlib import Path

import uvicorn

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import INSTALL, dirs
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.host.own import TOKEN_FORM
from hostbox.host.plan import SharedKernel, VirtualMachine, isolation
from hostbox.host.probe import PORT, command
from hostbox.lock import claim, hold, holder
from hostbox.mcp.server import remote
from hostbox.runtime.base import Runtime, RuntimeUnavailable
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.store.store import Store

ADDRESS = "127.0.0.1"
GRACE_SECONDS = 5
RUNTIMES = ("docker", "fake", "firecracker")
HOSTBOX_UP_WALL = SharedKernel(
    "hostbox up runs the docker runtime",
    "install hostbox on a Linux host where KVM works",
)
FAKE_TEMPLATE = t.Template(
    id="base", version="fake", digest="sha256:fake", desktop=False, min_mem_mib=256
)


class CannotStart(Exception):
    pass


def listen(address: str, port: int) -> socket.socket:
    """asyncio sets TCP_NODELAY only where proto says TCP, and create_server says 0."""
    listener = socket.create_server((address, port))
    listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return listener


def owner_token(path: Path) -> str:
    if not path.exists():
        if path.parent == INSTALL.config:
            raise CannotStart(
                f"{path} is missing: run sudo hostbox host install --from RELEASE"
            )
        made = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(made, "w") as file:
            file.write(f"hbo_{secrets.token_urlsafe(32)}")
    token = path.read_text()
    if not re.fullmatch(TOKEN_FORM, token):
        raise CannotStart(f"{path} is not a hostbox token")
    return token


def runtime_kind(asked: str | None, config: dict) -> str:
    return asked or config.get("runtime", "docker")


def started_runtime(kind: str, config: dict, install_id: str) -> tuple[Runtime, dict]:
    if kind == "fake":
        capabilities = Capabilities(True, False, False, False, 0)
        state_dir = dirs().data / "fake"
        templates = (FAKE_TEMPLATE,)
        return FakeRuntime(capabilities, install_id, None, templates, state_dir), {}
    if kind == "firecracker":
        try:
            runtime = FirecrackerRuntime(install_id, dirs().data)
        except RuntimeUnavailable as why:
            raise CannotStart(f"cannot run Firecracker: {why.reason}") from why
        virt = command(("systemd-detect-virt", "--vm")).strip()
        version = command(("firecracker", "--version")).split("\n")[0]
        wall = isolation(VirtualMachine(), nested=virt not in ("", "none"))
        return runtime, {"runtime_version": version, **wall}
    pool = DiskPool(Path(config["disk_pool"])) if "disk_pool" in config else None
    parent = config.get("cgroup_parent")
    runtime = DockerRuntime(install_id, cgroup_parent=parent, pool=pool)
    try:
        version = asyncio.run(runtime.version())
    except RuntimeUnavailable as why:
        raise CannotStart(f"cannot reach Docker: {why.reason}") from why
    wall = isolation(HOSTBOX_UP_WALL, False, runtime.capabilities().disk_limit)
    return runtime, {"runtime_version": version, **wall}


def host_from(config: dict, **facts) -> Host:
    pool, limits = config.get("pool", {}), config.get("limits", {})
    names = config.get("server", {}).get("allowed_hosts", ())
    budget = t.Budget(
        max_instances=pool.get("max_instances", 4),
        mem_budget_mib=pool.get("mem_budget_mib", 2048),
        vcpu_budget=pool.get("vcpu_budget", 4),
    )
    return Host(
        budget=budget, max_queue=pool.get("max_queue", 1000),
        max_machine_mem_mib=limits.get("max_machine_mem_mib", 2048),
        max_machine_vcpus=limits.get("max_machine_vcpus", 2),
        disk_budget_gib=limits.get("disk_budget_gib", 20),
        allowed_hosts=tuple(name.lower() for name in names),
        **(facts | config.get("isolation", {})),
    )  # fmt: skip


def detached(log: Path) -> None:
    os.setsid()
    output = os.open(log, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    os.dup2(os.open(os.devnull, os.O_RDONLY), 0)
    os.dup2(output, 1)
    os.dup2(output, 2)


def confirmed(url: str, pid: int, log: Path) -> dict:
    try:
        Client(url, None).healthz()
    except HostboxError as error:
        raise CannotStart(f"hostboxd did not start; read {log}") from error
    return {"url": url, "pid": pid}


def up(asked: str | None = None, detach: bool = False) -> dict | None:
    where = dirs()
    os.umask(0o077)
    ours = [p for p in (where.config, where.data, where.run) if p != INSTALL.config]
    for path in ours:
        path.mkdir(mode=0o700, exist_ok=True)
    if where.data.stat().st_uid != os.getuid():
        raise CannotStart(f"this user does not own {where.data}")
    for path in ours:
        path.chmod(0o700)
    token_file = where.config / "token"
    token = owner_token(token_file)
    path = where.config / "config.toml"
    config = tomllib.loads(path.read_text()) if path.exists() else {}
    if (kind := runtime_kind(asked, config)) not in RUNTIMES:
        raise CannotStart(f"this hostbox has no {kind} runtime")
    pid_file, log = where.run / "hostboxd.pid", where.run / "hostboxd.log"
    if (lock := hold(pid_file)) is None:
        raise CannotStart(f"hostboxd is already running (pid {holder(pid_file)})")
    port = int(os.environ.get("HOSTBOX_PORT", PORT))
    try:
        listener = listen(ADDRESS, port)
    except OSError as error:
        raise CannotStart(f"cannot listen on {ADDRESS}:{port}: {error}") from error
    url = f"http://{ADDRESS}:{listener.getsockname()[1]}"
    (where.run / "hostboxd.url").write_text(url)
    if detach and (pid := os.fork()):
        listener.close()
        return confirmed(url, pid, log)
    if detach:
        detached(log)
        claim(lock)
    store = Store(where.data / "hostbox.sqlite3")
    runtime, facts = started_runtime(kind, config, store.meta.install_id)
    host = host_from(config, **facts)
    app = create_app(store, runtime, host, token, token_file=token_file, mcp=remote)
    print(f"hostboxd running on {url}", file=sys.stderr, flush=True)
    config = uvicorn.Config(app, timeout_graceful_shutdown=GRACE_SECONDS)
    uvicorn.Server(config).run(sockets=[listener])
    return None
