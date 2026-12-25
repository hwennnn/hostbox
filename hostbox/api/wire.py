"""Validate request bodies and translate API field names."""

import json
import platform
import re
from collections.abc import Collection
from datetime import UTC, datetime
from difflib import get_close_matches
from socket import gethostname
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from hostbox.api.errors import ApiError
from hostbox.domain import lifecycle
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import PROXY_NAMES

HOME = "/data/home"
PATH_CAP = 4096
SQLITE_MOST = 2**63 - 1
RESERVED_ENV = {
    "PATH", "HOME", "USER", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY", "CODEX_API_KEY", "BASH_ENV", "ENV", "BASHOPTS", "SHELLOPTS",
    "PS4", "GCONV_PATH",
}  # fmt: skip
RESERVED_PREFIXES = ("HOSTBOX_", "LD_")


def outside(low: int, high: int) -> AfterValidator:
    def check(value: int) -> int:
        if low <= value <= high:
            raise ValueError(f"must not be {low} to {high}")
        return value

    return AfterValidator(check)


def guest_names(env: dict[str, str]) -> dict[str, str]:
    for name in env:
        if name in PROXY_NAMES:
            raise ValueError(f"{name} is set by hostbox: the proxy is the one way out")
        if name in RESERVED_ENV or name.startswith(RESERVED_PREFIXES):
            raise ValueError(f"{name} is reserved")
    return env


def no_nul(text: str) -> str:
    if "\0" in text:
        raise ValueError("must not hold a NUL byte")
    return text


def absolute(path: str) -> str:
    if not path.startswith("/"):
        raise ValueError(f"{path} is not an absolute path")
    return path


def fits_a_path(path: str) -> str:
    if len(path.encode()) > PATH_CAP:
        raise ValueError(f"must be at most {PATH_CAP} bytes")
    return path


def at_most_64_kib(text: str) -> str:
    if len(text.encode()) > 2**16:
        raise ValueError("must be at most 64 KiB")
    return text


EnvName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")]
GuestText = Annotated[str, AfterValidator(no_nul)]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
Name = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
Hostname = Annotated[
    str, Field(max_length=253, pattern=r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
]
Ref = Annotated[str, Field(min_length=1)]
Env = Annotated[dict[EnvName, str], Field(max_length=64), AfterValidator(guest_names)]
Metadata = Annotated[
    dict[Label, Annotated[str, Field(max_length=512)]], Field(max_length=32)
]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @classmethod
    def parse(cls, raw: bytes) -> Self:
        try:
            return cls.model_validate_json(raw or b"{}")
        except ValidationError as error:
            first = error.errors()[0]
        name = ".".join(map(str, first["loc"])) or "body"
        if first["type"] == "extra_forbidden":
            closest = get_close_matches(name, cls.model_fields, 1, 0)
            message = f"unknown field {name!r}; closest known field: {closest}"
            raise ApiError(Http.UNKNOWN_FIELD, message)
        said = first["msg"].removeprefix("Value error, ")
        raise ApiError(Http.BAD_REQUEST, f"{name}: {said}")


class Egress(Body):
    mode: Literal["none", "allowlist"] = "none"
    hosts: list[Hostname] = Field([], max_length=64)


class Settings(Body):
    name: Name | None = None
    priority: t.Priority | None = None
    idleAction: t.IdleAction | None = None
    idleAfterSeconds: int | None = Field(None, ge=60, le=86400)
    maxRunMinutes: Annotated[int, Field(ge=-1, le=10080), outside(0, 0)] | None = None
    startOnBoot: bool | None = None
    deleteAfterSeconds: int | None = Field(None, ge=60, le=2592000)
    egress: Egress | None = None
    secrets: list[str] | None = None
    metadata: Metadata | None = None


class Patch(Settings):
    deleteAfterSeconds: (
        Annotated[int, Field(ge=0, le=2592000), outside(1, 59)] | None
    ) = None


class Create(Settings):
    templateId: str = "base"
    snapshotId: str | None = None
    vcpus: int | None = Field(None, ge=1)
    memMiB: int | None = Field(None, ge=256)
    persistentDiskGiB: int = Field(5, ge=1, le=100)
    desiredState: Literal["running", "stopped"] = "running"
    env: Env = {}
    failFast: bool = False


class SaveSnapshot(Body):
    name: Name


class Fork(Body):
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,60}$")]
    count: int = Field(1, ge=1, le=5)


class Stop(Body):
    timeoutSeconds: int = Field(10, ge=0, le=600)


class Pair(Body):
    code: str
    machineId: Ref | None = None


class Session(Body):
    code: str | None = None
    token: str | None = None


class NewToken(Body):
    name: Name
    scope: t.TokenScope = t.TokenScope.OWN
    machineId: Ref | None = None
    maxMachines: int = Field(4, ge=1, le=SQLITE_MOST)
    expiresInDays: int | None = Field(90, ge=1, le=365)

    @model_validator(mode="after")
    def coherent(self) -> Self:
        if self.scope in ("all", "owner") and self.expiresInDays is None:
            raise ValueError(f"an {self.scope} token must have an expiry")
        if (self.scope is t.TokenScope.MACHINE) != (self.machineId is not None):
            raise ValueError("machineId goes with scope machine, and only with it")
        return self


class Revoke(Body):
    stopMachines: bool = False


class Lease(Body):
    ttlSeconds: int = Field(300, ge=30, le=3600)


class Seen(BaseModel):
    """The desktop object a viewer last read: its wait answers once this moves."""

    model_config = ConfigDict(extra="ignore", strict=True)
    controller: Literal["agent", "human"]
    controllerSince: str | None
    yours: bool
    humanRequested: dict | None


class Desktop(Body):
    action: Literal["status", "start", "stop", "takeover", "handback",
                    "request_human", "clear_request"] = "status"  # fmt: skip
    width: int = Field(1280, ge=320, le=3840)
    height: int = Field(800, ge=240, le=2160)
    reason: str | None = Field(None, min_length=1, max_length=256)
    waitSeconds: int = Field(0, ge=0, le=60)
    seen: Seen | None = None


class Drain(Body):
    resume: bool = False


class Gc(Body):
    disks: bool = False
    snapshots: bool = False
    templates: bool | list[str] = False


def lease_id(value: str) -> str:
    if not re.fullmatch("[A-Za-z0-9_.-]{1,64}", value):
        raise ApiError(Http.BAD_REQUEST, "leaseId: 1 to 64 of A-Za-z0-9_.-")
    return value


class Exec(Body):
    cmd: Annotated[GuestText, AfterValidator(at_most_64_kib)] | None = None
    argv: list[GuestText] | None = Field(None, min_length=1)
    cwd: Annotated[GuestText, AfterValidator(absolute)] | None = None
    envs: Annotated[
        dict[EnvName, GuestText], Field(max_length=64), AfterValidator(guest_names)
    ] = {}
    stdin: str | None = None
    timeoutSeconds: int = Field(60, ge=1, le=600)

    @model_validator(mode="after")
    def one_command(self) -> Self:
        if (self.cmd is None) == (self.argv is None):
            raise ValueError("set exactly one of cmd and argv")
        return self


def wait_seconds(value: str) -> int:
    if not re.fullmatch("[0-9]{1,2}s", value) or int(value[:-1]) > 30:
        raise ValueError("write it like 25s, at most 30s")
    return int(value[:-1])


class Query(Body):
    model_config = ConfigDict(extra="ignore", strict=False)


def query[T: Query](request, shape: type[T]) -> T:
    given = {k: v for k, v in request.query_params.items() if v}
    return shape.parse(json.dumps(given).encode())


FilePath = Annotated[GuestText, AfterValidator(absolute), AfterValidator(fits_a_path)]


class Listing(Query):
    path: FilePath = HOME


class FileRead(Query):
    path: FilePath


class FileWrite(FileRead):
    parents: bool = False
    mode: str = Field("0644", pattern=r"^[0-7]{3,4}$")


class Wait(Query):
    wait: Annotated[str, AfterValidator(wait_seconds)] = Field(
        "0s", validate_default=True
    )


class MadeBy(Query):
    madeBy: str | None = None


class Page(Query):
    limit: int = Field(50, ge=1, le=200)
    cursor: str | None = None


class MachinePage(Page):
    state: t.MachineState | None = None


class OperationPage(Page):
    machineId: str | None = None
    state: t.OperationState | None = None


def stamp(at: datetime | None) -> str | None:
    if at is None:
        return None
    return at.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def capabilities(caps: Capabilities) -> dict[str, bool]:
    return {
        "suspend": caps.suspend, "liveSnapshot": caps.live_snapshot,
        "diskLimit": caps.disk_limit, "rootInGuest": caps.root_in_guest,
        "copyOnWrite": caps.copy_on_write,
    }  # fmt: skip


def template(x: t.Template, machines: int, snapshots: int) -> dict[str, object]:
    return {
        "id": x.id, "version": x.version, "digest": x.digest, "desktop": x.desktop,
        "minMemMiB": x.min_mem_mib, "vcpus": x.vcpus,
        "egressHosts": list(x.egress_hosts),
        "built": True, "bytes": x.bytes, "machines": machines, "snapshots": snapshots,
        "beforeInstall": x.before_install,
    }  # fmt: skip


def host(state) -> dict[str, object]:
    h, budget, runtime = state.host, state.host.budget, state.runtime
    return {
        "installId": state.store.meta.install_id, "hostname": gethostname(),
        "arch": platform.machine(),
        "runtime": {"kind": runtime.kind, "version": h.runtime_version},
        "capabilities": capabilities(runtime.capabilities()),
        "isolation": {"boundary": h.boundary, "nested": h.nested,
                      "statement": h.statement},
        "pool": {"maxInstances": budget.max_instances, "maxQueue": h.max_queue,
                 "memBudgetMiB": budget.mem_budget_mib,
                 "vcpuBudget": budget.vcpu_budget},
        "limits": {"maxMachineMemMiB": h.max_machine_mem_mib,
                   "maxMachineVcpus": h.max_machine_vcpus,
                   "diskBudgetGiB": h.disk_budget_gib},
        "draining": state.converger.draining,
    }  # fmt: skip


def has_desktop(state, m: t.Machine) -> bool:
    return any(
        x.desktop for x in state.templates
        if (x.id, x.version) == (m.template_id, m.template_version)
    )  # fmt: skip


def newer_version(state, m: t.Machine) -> str | None:
    """The version a create by id alone gets, when the machine runs an older one the
    runtime lists. One from before this install is another's to keep, and one no
    longer listed is gone rather than older, so neither is marked."""
    versions = [x for x in state.templates if x.id == m.template_id]
    mine = [x for x in versions if x.version == m.template_version]
    if not mine or mine[0].before_install or versions[-1] in mine:
        return None
    return versions[-1].version


def machine(state, tx, m: t.Machine) -> dict[str, object]:
    caps, active = state.runtime.capabilities(), tx.active_operation(m.id)
    error = m.last_error_code
    running = m.state is t.MachineState.RUNNING
    preserved = running and tx.last_run(m.id).type is t.OperationType.RESUME
    return {
        "id": m.id, "name": m.name, "state": m.state, "desiredState": m.desired_state,
        "revision": m.revision, "operationId": active and active.id,
        "template": {"id": m.template_id, "version": m.template_version,
                     "digest": m.template_digest,
                     "newerVersion": newer_version(state, m)},
        "spec": {"vcpus": m.vcpus, "memMiB": m.mem_mib,
                 "persistentDiskGiB": m.disk_gib},
        "storage": {"mountPath": "/data", "persistent": True,
                    "limitEnforced": caps.disk_limit, "usedBytes": None},
        "runtime": {"kind": state.runtime.kind, "ready": running,
                    "instanceId": m.instance_id, "processesPreserved": preserved},
        "capabilities": capabilities(caps) | {"desktop": has_desktop(state, m)},
        "slotHeld": m.instance_id is not None, "priority": m.priority,
        "idleAction": m.idle_action, "idleAfterSeconds": m.idle_after_seconds,
        "maxRunMinutes": m.max_run_minutes, "startOnBoot": m.start_on_boot,
        "deleteAt": stamp(m.delete_at),
        "egress": {"mode": m.egress_mode, "hosts": list(m.egress_hosts)},
        "secrets": list(m.secrets), "metadata": m.metadata, "env": m.env,
        "snapshotId": m.snapshot_id, "tokenId": m.token_id,
        "lastError": error and {
            "code": error, "at": stamp(m.last_error_at),
            "message": m.last_error_message or lifecycle.SAYS[error],
        },
        "autoStoppedAt": stamp(m.auto_stopped_at),
        "lastActivityAt": stamp(m.last_activity_at),
        "runStartedAt": stamp(m.run_started_at), "readyAt": stamp(m.ready_at),
        "createdAt": stamp(m.created_at), "updatedAt": stamp(m.updated_at),
    }  # fmt: skip


def snapshot(s: t.Snapshot, gone: Collection[str] = ()) -> dict[str, object]:
    missing = s.id in gone and s.state is t.SnapshotState.READY
    return {
        "id": s.id, "name": s.name, "machineId": s.machine_id,
        "template": {"id": s.template_id, "version": s.template_version},
        "persistentDiskGiB": s.disk_gib, "state": "missing" if missing else s.state,
        "sizeBytes": s.size_bytes, "createdAt": stamp(s.created_at),
        "tokenId": s.token_id,
    }  # fmt: skip


def operation(state, tx, op: t.Operation) -> dict[str, object]:
    code = op.error_code
    # An ended operation keeps its last phase, so the phase alone does not say it waits.
    waits = (
        op.state in (t.OperationState.QUEUED, t.OperationState.RUNNING)
        and op.phase is t.OperationPhase.WAITING_FOR_SLOT
    )
    body = {
        "id": op.id, "machineId": op.machine_id, "type": op.type, "state": op.state,
        "phase": op.phase, "trigger": op.trigger,
        "queuePosition": tx.queue_position(op.id) if waits else None,
        "error": code and {"code": code, "message": op.error_message or code,
                           "retryable": code.retryable, "retryAfterSeconds": None},
        "createdAt": stamp(op.created_at), "updatedAt": stamp(op.updated_at),
        "steps": list(op.steps),
    }  # fmt: skip
    if op.type is t.OperationType.SNAPSHOT:
        body["snapshotId"] = lifecycle.snapshot_of(op)
    if op.state is t.OperationState.SUCCEEDED:
        body["machine"] = machine(state, tx, tx.machine(op.machine_id))
    return body


def token(x: t.Token, machines: int) -> dict[str, object]:
    return {
        "id": x.id, "name": x.name, "scope": x.scope, "machineId": x.machine_id,
        "maxMachines": x.max_machines, "machines": machines,
        "createdAt": stamp(x.created), "expiresAt": stamp(x.expires),
        "lastUsedAt": stamp(x.last_used), "revokedAt": stamp(x.revoked),
        "madeBy": x.made_by,
    }  # fmt: skip
