"""Immutable records shared by the lifecycle rules and the store."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import NewType

from hostbox.domain.errors import MachineErrorCode, OperationErrorCode

MachineId = NewType("MachineId", str)
OperationId = NewType("OperationId", str)
InstanceId = NewType("InstanceId", str)
SnapshotId = NewType("SnapshotId", str)
ExecId = NewType("ExecId", str)
TokenId = NewType("TokenId", str)
InstallId = NewType("InstallId", str)


MachineState = StrEnum(
    "MachineState",
    "CREATING STARTING RUNNING STOPPING STOPPED SUSPENDING SUSPENDED RESUMING "
    "DELETING DELETED ERROR",
)
RESTING_STATES = frozenset(
    map(MachineState, ("running", "stopped", "suspended", "deleted", "error"))
)
TRANSITIONAL_STATES = frozenset(MachineState) - RESTING_STATES

DesiredState = StrEnum("DesiredState", "RUNNING SUSPENDED STOPPED DELETED")
Priority = StrEnum("Priority", "INTERACTIVE BATCH")
IdleAction = StrEnum("IdleAction", "STOP SUSPEND NONE")
EgressMode = StrEnum("EgressMode", "NONE ALLOWLIST")
SnapshotState = StrEnum("SnapshotState", "SAVING READY DELETING")

OperationType = StrEnum(
    "OperationType", "CREATE START STOP SUSPEND RESUME DELETE SNAPSHOT UPDATE_EGRESS"
)
OperationState = StrEnum("OperationState", "QUEUED RUNNING SUCCEEDED FAILED")
OperationPhase = StrEnum(
    "OperationPhase",
    "MAKING_DISK WAITING_FOR_SLOT LAUNCHING WAITING_READY SAVING_MEMORY DESTROYING "
    "REMOVING_DISK COPYING_DISK",
)
OperationTrigger = StrEnum(
    "OperationTrigger", "API IDLE MAX_RUN DELETE_AT RECONCILER SHUTDOWN"
)


@dataclass(frozen=True, slots=True, kw_only=True)
class Budget:
    max_instances: int
    mem_budget_mib: int
    vcpu_budget: int

# The templates whose sources a release carries, for `hostbox template build`.
SOURCES = ("dev", "desktop", "agent")


@dataclass(frozen=True, slots=True, kw_only=True)
class Template:
    id: str
    version: str
    digest: str
    desktop: bool
    min_mem_mib: int
    egress_hosts: tuple[str, ...] = ()
    vcpus: int = 1
    bytes: int | None = None
    before_install: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Machine:
    id: MachineId
    name: str
    state: MachineState
    desired_state: DesiredState
    revision: int
    template_id: str
    template_version: str
    template_digest: str
    vcpus: int
    mem_mib: int
    disk_gib: int
    priority: Priority
    idle_action: IdleAction
    idle_after_seconds: int
    max_run_minutes: int
    delete_at: datetime | None
    egress_mode: EgressMode
    egress_hosts: tuple[str, ...]
    secrets: tuple[str, ...]
    metadata: Mapping[str, str]
    env: Mapping[str, str]
    snapshot_id: SnapshotId | None
    instance_id: InstanceId | None
    last_activity_at: datetime
    auto_stopped_at: datetime | None
    run_started_at: datetime | None
    ready_at: datetime | None
    last_error_code: MachineErrorCode | None
    last_error_message: str | None
    last_error_at: datetime | None
    created_at: datetime
    updated_at: datetime
    token_id: TokenId | None = None
    start_on_boot: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class Operation:
    id: OperationId
    machine_id: MachineId
    type: OperationType
    state: OperationState
    phase: OperationPhase | None
    trigger: OperationTrigger
    priority: Priority
    enqueued_at: datetime
    grace_seconds: int | None
    error_code: OperationErrorCode | None
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    token_id: TokenId | None = None
    steps: tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class Slot:
    machine_id: MachineId
    instance_id: InstanceId
    vcpus: int
    mem_mib: int
    acquired_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Snapshot:
    id: SnapshotId
    name: str
    machine_id: MachineId
    template_id: str
    template_version: str
    disk_gib: int
    size_bytes: int
    state: SnapshotState
    created_at: datetime
    token_id: TokenId | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Idempotency:
    key: str
    fingerprint: str
    status: int
    response: str
    created_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Lease:
    machine_id: MachineId
    lease_id: str
    expires_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Exec:
    id: ExecId
    machine_id: MachineId
    command: str
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    started_at: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    seq: int
    at: datetime
    kind: str
    machine_id: MachineId | None
    operation_id: OperationId | None
    data: Mapping[str, object]


TokenScope = StrEnum("TokenScope", "OWN MACHINE ALL OWNER")


@dataclass(frozen=True, slots=True, kw_only=True)
class Token:
    id: TokenId
    name: str
    scope: TokenScope
    machine_id: MachineId | None
    max_machines: int
    sha256: str
    created: datetime
    expires: datetime | None
    last_used: datetime | None
    revoked: datetime | None
    made_by: TokenId | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class Audit:
    seq: int | None
    at: datetime
    token_id: TokenId
    token_name: str
    scope: TokenScope
    call: str
    machine_id: str | None
    status: int
    code: str | None
    command: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class Secret:
    name: str
    value: str
    delivery: str
    hosts: tuple[str, ...]
    header: str
    format: str
    version: int
    updated: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class Meta:
    install_id: InstallId
    schema_version: int
    runtime: str | None
