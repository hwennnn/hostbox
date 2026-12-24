"""Define stable error codes, HTTP statuses and retry policies."""

from enum import Enum, StrEnum, auto
from typing import Self


class Retryable(Enum):
    NO = auto()
    YES = auto()
    PER_RESPONSE = auto()


class HttpErrorCode(StrEnum):
    status: int
    retryable: Retryable

    def __new__(cls, code: str, status: int, retryable: Retryable) -> Self:
        member = str.__new__(cls, code)
        member._value_ = code
        member.status = status
        member.retryable = retryable
        return member

    BAD_REQUEST = "bad_request", 400, Retryable.NO
    UNKNOWN_FIELD = "unknown_field", 400, Retryable.NO
    SPEC_NOT_ALLOWED = "spec_not_allowed", 400, Retryable.NO
    FEATURE_DISABLED = "feature_disabled", 400, Retryable.NO
    MISSING_KEY = "missing_key", 401, Retryable.NO
    INVALID_KEY = "invalid_key", 401, Retryable.NO
    INVALID_TICKET = "invalid_ticket", 401, Retryable.NO
    PERMISSION_DENIED = "permission_denied", 403, Retryable.NO
    NOT_FOUND = "not_found", 404, Retryable.NO
    MISSING_PARENT = "missing_parent", 404, Retryable.NO
    OPERATION_CONFLICT = "operation_conflict", 409, Retryable.PER_RESPONSE
    IDEMPOTENCY_CONFLICT = "idempotency_conflict", 409, Retryable.NO
    MACHINE_NOT_RUNNING = "machine_not_running", 409, Retryable.NO
    MACHINE_NOT_STOPPED = "machine_not_stopped", 409, Retryable.NO
    DELETE_CONFIRMATION_REQUIRED = "delete_confirmation_required", 409, Retryable.NO
    NAME_TAKEN = "name_taken", 409, Retryable.NO
    UNSUPPORTED_ON_RUNTIME = "unsupported_on_runtime", 409, Retryable.NO
    DESKTOP_NOT_RUNNING = "desktop_not_running", 409, Retryable.NO
    CONTROL_HELD = "control_held", 409, Retryable.YES
    NOT_A_FILE = "not_a_file", 409, Retryable.NO
    TOO_LARGE = "too_large", 413, Retryable.NO
    QUOTA_EXCEEDED = "quota_exceeded", 429, Retryable.PER_RESPONSE
    CONCURRENCY_LIMIT = "concurrency_limit", 429, Retryable.YES
    INTERNAL = "internal", 500, Retryable.NO
    NO_CAPACITY = "no_capacity", 503, Retryable.YES
    HOST_UNAVAILABLE = "host_unavailable", 503, Retryable.PER_RESPONSE
    NO_SPACE = "no_space", 507, Retryable.NO


class OperationErrorCode(StrEnum):
    retryable: bool

    def __new__(cls, code: str, retryable: bool) -> Self:
        member = str.__new__(cls, code)
        member._value_ = code
        member.retryable = retryable
        return member

    SUPERSEDED = "superseded", False
    START_FAILED = "start_failed", True
    RESUME_FAILED = "resume_failed", False
    SUSPEND_FAILED = "suspend_failed", False
    DISK_FAILED = "disk_failed", False
    EGRESS_FAILED = "egress_failed", True
    NO_CAPACITY = "no_capacity", True
    HOST_UNAVAILABLE = "host_unavailable", True
    INTERNAL = "internal", False


MachineErrorCode = StrEnum(
    "MachineErrorCode",
    "INSTANCE_LOST OOM_KILLED START_FAILED RESUME_FAILED SUSPEND_FAILED DISK_MISSING "
    "IMAGE_MISSING DISK_OVER_LIMIT",
)
