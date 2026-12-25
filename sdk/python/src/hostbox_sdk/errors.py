"""Map stable HTTP and operation error codes to catchable exceptions."""

class HostboxError(Exception):
    """A refusal from hostboxd, or a failed operation. Branch on `code`."""

    code = "internal"

    def __init__(self, error: dict, status: int | None = None) -> None:
        super().__init__(error.get("message", ""))
        self.error, self.status = error, status
        self.code = error.get("code", self.code)
        self.message: str = error.get("message", "")
        self.retryable: bool = bool(error.get("retryable"))
        self.retry_after_seconds: int | None = error.get("retryAfterSeconds")
        self.request_id: str | None = error.get("requestId")
        self.operation_id: str | None = error.get("operationId")


class BadRequest(HostboxError):
    """The request has invalid syntax or field values."""

    code = "bad_request"


class UnknownField(HostboxError):
    """The request contains a field the server does not recognize."""

    code = "unknown_field"


class SpecNotAllowed(HostboxError):
    """The requested machine settings fall outside the host policy."""

    code = "spec_not_allowed"


class FeatureDisabled(HostboxError):
    """The host has disabled this feature."""

    code = "feature_disabled"


class MissingKey(HostboxError):
    """The request lacks an authentication credential."""

    code = "missing_key"


class InvalidKey(HostboxError):
    """The supplied credential was rejected."""

    code = "invalid_key"


class InvalidTicket(HostboxError):
    """The access ticket is invalid or has expired."""

    code = "invalid_ticket"


class PermissionDenied(HostboxError):
    """The credential lacks permission for this action."""

    code = "permission_denied"


class NotFound(HostboxError):
    """The requested resource could not be found."""

    code = "not_found"


class MissingParent(HostboxError):
    """The destination directory does not exist."""

    code = "missing_parent"


class OperationConflict(HostboxError):
    """Another operation conflicts with this request."""

    code = "operation_conflict"


class IdempotencyConflict(HostboxError):
    """The same idempotency key was used for a different request."""

    code = "idempotency_conflict"


class MachineNotRunning(HostboxError):
    """The action requires a running machine."""

    code = "machine_not_running"


class MachineNotStopped(HostboxError):
    """The action requires a stopped machine."""

    code = "machine_not_stopped"


class DeleteConfirmationRequired(HostboxError):
    """X-Confirm-Delete must match the machine or snapshot ID or name."""

    code = "delete_confirmation_required"


class NameTaken(HostboxError):
    """Another resource already uses this name."""

    code = "name_taken"


class UnsupportedOnRuntime(HostboxError):
    """The selected runtime cannot perform this action."""

    code = "unsupported_on_runtime"


class DesktopNotRunning(HostboxError):
    """The desktop is unavailable on this machine."""

    code = "desktop_not_running"


class ControlHeld(HostboxError):
    """Another client holds the desktop controls."""

    code = "control_held"


class NotAFile(HostboxError):
    """The requested path does not refer to a regular file."""

    code = "not_a_file"


class TooLarge(HostboxError):
    """The request or file exceeds the size limit."""

    code = "too_large"


class QuotaExceeded(HostboxError):
    """The request would exceed a quota."""

    code = "quota_exceeded"


class ConcurrencyLimit(HostboxError):
    """Too many requests are already in progress."""

    code = "concurrency_limit"


class Internal(HostboxError):
    """The server encountered an unexpected failure."""

    code = "internal"


class NoCapacity(HostboxError):
    """The pool cannot currently accommodate this request."""

    code = "no_capacity"


class HostUnavailable(HostboxError):
    """The host or its runtime could not be reached."""

    code = "host_unavailable"


class NoSpace(HostboxError):
    """The host lacks enough free storage."""

    code = "no_space"


class Superseded(HostboxError):
    """A newer request replaced the operation."""

    code = "superseded"


class StartFailed(HostboxError):
    """The guest failed to start."""

    code = "start_failed"


class ResumeFailed(HostboxError):
    """The guest could not be restored from suspension."""

    code = "resume_failed"


class SuspendFailed(HostboxError):
    """The guest could not be suspended."""

    code = "suspend_failed"


class DiskFailed(HostboxError):
    """The operation failed while managing the guest disk."""

    code = "disk_failed"


class EgressFailed(HostboxError):
    """The host could not configure outbound access."""

    code = "egress_failed"


BY_CODE = {kind.code: kind for kind in HostboxError.__subclasses__()}


def raised(error: dict, status: int | None = None) -> HostboxError:
    """A code this version does not know is still a HostboxError, with its code."""
    return BY_CODE.get(error.get("code", ""), HostboxError)(error, status)
