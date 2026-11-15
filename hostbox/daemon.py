import asyncio
import os
import re
import secrets
import socket
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import uvicorn

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.api.linger import Lingering
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import INSTALL, dirs
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.engine.converger import network
from hostbox.host.own import TOKEN_FORM
from hostbox.host.plan import SharedKernel, VirtualMachine, isolation
from hostbox.host.probe import PORT, command, in_apple_vm
from hostbox.lock import claim, hold, holder
from hostbox.mcp.server import remote
from hostbox.runtime.base import ProxyOnly, Runtime, RuntimeUnavailable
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
FAKE_DESKTOP = replace(FAKE_TEMPLATE, id="desktop", desktop=True, min_mem_mib=2048)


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


def granting(store: Store):
    """Reads a secret as the proxy takes it: hosts, header, and the header's value."""

    def grant(name: str) -> dict | None:
        with store.transaction() as tx:
            found = tx.secret(name)
        if found is None:
            return None
        value = found.format.replace("{value}", found.value)
        return {"hosts": list(found.hosts), "header": found.header, "value": value}

    return grant


def allowing(store: Store):
    """Reads each machine's hosts as the store holds them now, so a change reaches
    the proxy with no restart of the guest, and a restart of hostboxd sends no
    older list. A machine with no allowlist is left out."""

    def allowed() -> dict[str, list[str]]:
        with store.transaction() as tx:
            machines = tx.live_machines()
        chosen = {m.id: network(m) for m in machines}
        return {i: list(n.hosts) for i, n in chosen.items() if isinstance(n, ProxyOnly)}

    return allowed


def started_runtime(
    kind: str, config: dict, install_id: str, grant=lambda name: None,
    allowed=None,
) -> tuple[Runtime, dict]:  # fmt: skip
    if kind == "fake":
        capabilities = Capabilities(True, False, False, False, 0)
        state_dir = dirs().data / "fake"
        templates = (FAKE_TEMPLATE, FAKE_DESKTOP)
        runtime = FakeRuntime(
            capabilities, install_id, None, templates, state_dir, recording=False
        )
        return runtime, {}
    if kind == "firecracker":
        try:
            runtime = FirecrackerRuntime(
                install_id, dirs().data, allowed=allowed, grant=grant,
                authority=dirs().data / "egress-authority.json",
            )  # fmt: skip
        except RuntimeUnavailable as why:
            raise CannotStart(f"cannot run Firecracker: {why.reason}") from why
        virt = command(("systemd-detect-virt", "--vm")).strip()
        version = command((str(runtime.firecracker), "--version")).split("\n")[0]
        nested = virt not in ("", "none")
        wall = isolation(VirtualMachine(), nested, apple_vm=in_apple_vm())
        return runtime, {"runtime_version": version, **wall}
    pool = DiskPool(Path(config["disk_pool"])) if "disk_pool" in config else None
    parent = config.get("cgroup_parent")
    runtime = DockerRuntime(
        install_id, cgroup_parent=parent, pool=pool, grant=grant, allowed=allowed,
        authority=dirs().data / "egress-authority.json",
    )  # fmt: skip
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
    served = listener.getsockname()[1]
    url = f"http://{ADDRESS}:{served}"
    (where.run / "hostboxd.url").write_text(url)
    if detach and (pid := os.fork()):
        listener.close()
        return confirmed(url, pid, log)
    if detach:
        detached(log)
        claim(lock)
    store = Store(where.data / "hostbox.sqlite3")
    runtime, facts = started_runtime(
        kind, config, store.meta.install_id, granting(store), allowing(store)
    )
    host = host_from(config, **facts)
    try:
        app = create_app(
            store, runtime, host, token, token_file=token_file, mcp=remote, port=served
        )
    except ValueError as error:
        raise CannotStart(str(error)) from error
    print(f"hostboxd running on {url}", file=sys.stderr, flush=True)
    config = uvicorn.Config(
        app, http=Lingering, timeout_graceful_shutdown=GRACE_SECONDS
    )
    uvicorn.Server(config).run(sockets=[listener])
    return None
