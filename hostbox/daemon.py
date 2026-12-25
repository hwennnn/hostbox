"""Start hostboxd, select a runtime and serve the API."""

import asyncio
import logging
import logging.config
import os
import re
import secrets
import socket
import sys
import tomllib
import traceback
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import uvicorn

from hostbox import durable
from hostbox.api.app import create_app
from hostbox.api.denial import Denying
from hostbox.api.host import Host
from hostbox.api.linger import Lingering
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import INSTALL, dirs
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.engine.converger import network
from hostbox.engine.firewall import Firewall
from hostbox.host import builds
from hostbox.host.own import TOKEN_FORM
from hostbox.host.plan import SharedKernel, VirtualMachine, isolation
from hostbox.host.probe import PORT, command, in_apple_vm
from hostbox.host.units import FIREWALL_PATH, REFUSED
from hostbox.lock import claim, hold, holder
from hostbox.mcp.server import remote
from hostbox.runtime.base import ProxyOnly, Runtime, RuntimeUnavailable
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.docker_socket import API
from hostbox.runtime.fake import FakeRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime, disks_of
from hostbox.runtime.uid_claims import configured
from hostbox.store.store import SCHEMA_VERSION, NewerSchema, Store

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
FAKE_DESKTOP = replace(
    FAKE_TEMPLATE, id="desktop", desktop=True, min_mem_mib=2048, vcpus=2
)
NOT_YET = 1
LEVELS = {"info": logging.INFO, "debug": logging.DEBUG}
PACKAGE = Path(__file__).parent
PRIORITIES = {"DEBUG": 7, "INFO": 6, "WARNING": 4, "ERROR": 3, "CRITICAL": 2}
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
NAMED = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
FRAME = re.compile(r'[ |]*File "')


class CannotStart(Exception):
    """What only the owner can put right: systemd does not start hostboxd again."""

    code = REFUSED


class NotYet(CannotStart):
    """What can come right by itself, so systemd starts hostboxd again."""

    code = NOT_YET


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
    token = path.read_text(errors="replace")
    if not re.fullmatch(TOKEN_FORM, token):
        sudo = "sudo " if path.parent == INSTALL.config else ""
        mend = f"{sudo}hostbox token rotate-owner writes a new one"
        raise CannotStart(f"{path} is not a hostbox token: {mend}")
    return token


def read_config(path: Path) -> dict:
    """The installer always writes the config and its runtime, so an install's config
    missing or without one is no reason to guess, and run machines on another."""
    install = path.parent == INSTALL.config
    then = "sudo hostbox host install --from RELEASE" if install else "hostbox up"
    if not path.exists() and install:
        raise CannotStart(f"{path} is missing: run {then}, which writes it again")
    if not path.exists():
        return {}
    try:
        config = tomllib.loads(path.read_text(errors="replace"))
        if "runtime" in config or path.parent != INSTALL.config:
            return config
        why = "it names no runtime"
    except tomllib.TOMLDecodeError as error:
        why = str(error)
    raise CannotStart(f"{path} cannot be read ({why}): move it away and run {then}")


WEBSOCKET_LINES = ('%s - "WebSocket %s"', "connection open", "connection rejected")


def escaped(text: str) -> str:
    return CONTROL.sub(lambda c: NAMED.get(c[0], ascii(c[0])[1:-1]), text)


def traceback_lines(chunks: list[str]):
    """A frame keeps its lines. Any other part, such as an exception's text, which
    a guest or a caller can write, is one line with its newlines escaped."""
    for chunk in chunks:
        chunk = chunk.removesuffix("\n")
        yield from chunk.split("\n") if FRAME.match(chunk) else [escaped(chunk)]


def ours(record: logging.LogRecord) -> bool:
    """A library's DEBUG line can hold a request's headers, a ticket among them."""
    return record.levelno >= logging.INFO or record.name.split(".")[0] == "hostbox"


def no_request_line(record: logging.LogRecord) -> bool:
    """uvicorn writes a WebSocket's request line, with its query string, and its
    opening and end through its error logger. hostbox.api.journal writes them."""
    said = str(record.msg)
    return not said.startswith(WEBSOCKET_LINES) and said != "connection closed"


class Line(logging.Formatter):
    """Level, logger (or the module, for hostbox's root-logger lines), message, and
    traceback. Where stderr is the journal's stream, every line starts with the
    record's syslog priority, which the journal takes off, so -p picks by level."""

    def __init__(self) -> None:
        super().__init__()
        stream, err = os.environ.get("JOURNAL_STREAM"), os.fstat(2)
        self.journal = stream == f"{err.st_dev}:{err.st_ino}"

    def format(self, record: logging.LogRecord) -> str:
        where = Path(record.pathname).with_suffix("")
        if record.name == "root" and where.is_relative_to(PACKAGE):
            record.name = ".".join(where.relative_to(PACKAGE.parent).parts)
        lines = [escaped(f"{record.levelname} {record.name}: {record.getMessage()}")]
        if record.exc_info:
            lines += traceback_lines(traceback.format_exception(*record.exc_info))
        if record.stack_info:
            lines += record.stack_info.splitlines()
        prefix = f"<{PRIORITIES.get(record.levelname, 6)}>" if self.journal else ""
        return "\n".join(prefix + line for line in lines)


def log_level() -> int:
    given = os.environ.get("HOSTBOX_LOG_LEVEL", "info")
    if given.lower() not in LEVELS:
        raise CannotStart(f"HOSTBOX_LOG_LEVEL is {given!r}: set it to info or debug")
    return LEVELS[given.lower()]


def logs(level: int) -> None:
    """Every logger writes to stderr in one format. DEBUG is hostbox's alone, see
    `ours`, and uvicorn writes no request line, see `no_request_line`."""
    logging.config.dictConfig({
        "version": 1, "disable_existing_loggers": False,
        "formatters": {"line": {"()": Line}},
        "filters": {"ours": {"()": lambda: ours},
                    "requests": {"()": lambda: no_request_line}},
        "handlers": {
            "line": {"class": "logging.StreamHandler", "formatter": "line",
                     "filters": ["ours"]},
        },
        "loggers": {
            "uvicorn.error": {"level": logging.INFO, "filters": ["requests"]},
            "hostbox": {"level": level},
        },
        "root": {"level": logging.INFO, "handlers": ["line"]},
    })  # fmt: skip


def runtime_kind(asked: str | None, config: dict) -> str:
    return asked or config.get("runtime", "docker")


def machines(count: int) -> str:
    return f"{count} machine{'s' * (count != 1)}"


def store_at(path: Path) -> Store:
    """The database, or a refusal for one an upgrade left under an older release."""
    try:
        return Store(path)
    except NewerSchema as why:
        raise CannotStart(
            f"{why}, newer than this release's {SCHEMA_VERSION}: install the newer "
            "release again, then sudo hostbox host upgrade --rollback if this one is "
            "wanted, which puts back the database from before the upgrade"
        ) from why


def made_by(kind: str, data: Path, how: str) -> None:
    """Refuses a runtime that cannot have made the stored machines, before its
    reconciler reads every disk as gone: the database's record, then Firecracker's
    disk folder, which a database made before the record also has."""
    opened = store_at(data / "hostbox.sqlite3")
    with closing(opened) as store, store.transaction() as tx:
        rows = tx.machines_at_work()
        live = {m.id for m in rows if m.state is not t.MachineState.DELETED}
        disks, made = disks_of(data, store.meta.install_id), store.meta.runtime
    kept = live & {path.stem for path in disks.glob("*.ext4")}
    if live and made not in (None, kind):
        said, other = f"{made} made the {machines(len(live))} in this database;", made
    elif kind == "firecracker" and live and made is None and not disks.is_dir():
        # Once the database names Firecracker, a lost folder is disks to mark missing.
        said, other = (
            f"the database has {machines(len(live))}, names no runtime, and {disks}, "
            "where Firecracker keeps their disks, does not exist; put that folder "
            "back, or if their disks are gone run hostbox host made-by firecracker, or "
            "if Docker made them", "docker",
        )  # fmt: skip
    elif kind != "firecracker" and kept:
        said, other = (
            f"Firecracker keeps the disks of {machines(len(kept))} here in {disks};",
            "firecracker",
        )
    else:
        return
    raise CannotStart(f"cannot start the {kind} runtime: {said} {how.format(other)}")


def listed_disks(runtime: Runtime, kind: str) -> set[str]:
    try:
        return {disk.machine_id for disk in asyncio.run(runtime.list_disks())}
    except RuntimeUnavailable as why:
        raise NotYet(f"cannot list the {kind} runtime: {why.reason}") from why


def adopted(store: Store, runtime: Runtime, kind: str, how: str) -> None:
    """Records this runtime, once made_by let it through. A database that names none
    takes it only if it lists the disk of a live machine: an empty listing proves
    nothing, so the owner says which runtime made them."""
    with store.transaction() as tx:
        live = {m.id for m in tx.live_machines()}
    made = store.meta.runtime
    if made == kind:
        return
    if made is None and live and not live & listed_disks(runtime, kind):
        other = "firecracker" if kind == "docker" else "docker"
        said = (
            f"cannot start the {kind} runtime: the database has {machines(len(live))}"
            f", names no runtime, and {kind} lists none of their disks; if {kind} made"
            f" them and their disks are gone, run hostbox host made-by {kind}; if "
            f"{other} made them,"
        )
        raise CannotStart(f"{said} {how.format(other)}")
    store.record_runtime(kind)


def granting(store: Store):
    """Reads a secret as the proxy takes it: hosts, header, and the header's value."""

    def grant(name: str) -> dict | None:
        with store.read() as tx:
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
        with store.read() as tx:
            machines = tx.live_machines()
        chosen = {m.id: network(m) for m in machines}
        return {i: list(n.hosts) for i, n in chosen.items() if isinstance(n, ProxyOnly)}

    return allowed


def naming(store: Store):
    """The template versions this install's machines and snapshots name."""

    def named() -> set[tuple[str, str]]:
        with store.read() as tx:
            rows = [*tx.live_machines(), *tx.snapshots()]
        return {(x.template_id, x.template_version) for x in rows}

    return named


def started_runtime(
    kind: str, config: dict, install_id: str, grant=lambda name: None,
    allowed=None, installed: bool = False, named=set,
) -> tuple[Runtime, dict]:  # fmt: skip
    if kind == "fake":
        capabilities = Capabilities(True, False, False, False, 0)
        state_dir = dirs().data / "fake"
        templates = (FAKE_TEMPLATE, FAKE_DESKTOP)
        runtime = FakeRuntime(
            capabilities, install_id, None, templates, state_dir, recording=False
        )
        return runtime, {}
    uids = configured(config)
    if kind == "firecracker":
        try:
            runtime = FirecrackerRuntime(
                install_id, dirs().data, allowed=allowed, grant=grant,
                authority=dirs().data / "egress-authority.json", uids=uids,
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
    found = installed and durable.read_json(dirs().data / "labelled.json") or {}
    runtime = DockerRuntime(
        install_id, cgroup_parent=parent, pool=pool, grant=grant, allowed=allowed,
        authority=dirs().data / "egress-authority.json",
        holding=(lambda template_id: True) if installed else None, uids=uids,
        made=lambda: builds.tagging(dirs().data, False, RuntimeUnavailable),
        proxy_built=lambda *seen: builds.proxy_image(dirs().data, *seen),
        proxy_pulled=lambda image: builds.pulled(dirs().data, image),
        before=frozenset(found.get("images", ())), named=named,
        execs=dirs().run / "execs",
    )  # fmt: skip
    try:
        version = asyncio.run(runtime.version())
    except RuntimeUnavailable as why:
        if why.status == 400:  # it answered GET /version, which takes no parameter
            said = " ".join(str(why.reason).split())  # one line, as status shows one
            raise CannotStart(
                f"Docker refuses hostbox's Engine API {API} ({said}): run a "
                f"Docker Engine that serves API {API}, as Docker Engine 25 and newer do"
            ) from why
        raise NotYet(f"cannot reach Docker: {why.reason}") from why
    wall = isolation(HOSTBOX_UP_WALL, False, runtime.capabilities().disk_limit)
    return runtime, {"runtime_version": version, **wall}


def host_from(config: dict, **facts) -> Host:
    pool, limits = config.get("pool", {}), config.get("limits", {})
    names = config.get("server", {}).get("allowed_hosts", ())
    budget = t.Budget(
        max_instances=pool.get("max_instances", 4),
        mem_budget_mib=pool.get("mem_budget_mib", 2304),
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
        raise NotYet(f"hostboxd did not start; read {log}") from error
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
    config = read_config(path)
    logs(level := log_level())
    if (kind := runtime_kind(asked, config)) not in RUNTIMES:
        raise CannotStart(f"this hostbox has no {kind} runtime")
    pid_file, log = where.run / "hostboxd.pid", where.run / "hostboxd.log"
    if (lock := hold(pid_file)) is None:
        raise NotYet(f"hostboxd is already running (pid {holder(pid_file)})")
    how = "run hostbox up --runtime {}" if asked else f'set runtime = "{{}}" in {path}'
    made_by(kind, where.data, how)
    port = int(os.environ.get("HOSTBOX_PORT", PORT))
    try:
        listener = listen(ADDRESS, port)
    except OSError as error:
        raise NotYet(f"cannot listen on {ADDRESS}:{port}: {error}") from error
    served = listener.getsockname()[1]
    url = f"http://{ADDRESS}:{served}"
    if detach and (pid := os.fork()):
        listener.close()
        return confirmed(url, pid, log)
    if detach:
        detached(log)
        logs(level)
        claim(lock)
    where.publish(url)
    store = Store(where.data / "hostbox.sqlite3")
    runtime, facts = started_runtime(
        kind, config, store.meta.install_id, granting(store), allowing(store),
        installed=where.config == INSTALL.config, named=naming(store),
    )  # fmt: skip
    adopted(store, runtime, kind, how)
    host = host_from(config, **facts)
    try:
        app = create_app(
            store, runtime, host, token, token_file=token_file, mcp=remote, port=served,
            firewall=Firewall(Path(FIREWALL_PATH), mend=runtime.mend_route)
            if where.config == INSTALL.config else None,
        )
    except ValueError as error:
        raise CannotStart(str(error)) from error
    print(f"hostboxd running on {url}", file=sys.stderr, flush=True)
    config = uvicorn.Config(
        app, http=Lingering, ws=Denying, timeout_graceful_shutdown=GRACE_SECONDS,
        log_config=None, access_log=False,
    )
    uvicorn.Server(config).run(sockets=[listener])
    return None
