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


class BadRequest(HostboxError): code = "bad_request"
class UnknownField(HostboxError): code = "unknown_field"
class SpecNotAllowed(HostboxError): code = "spec_not_allowed"
class FeatureDisabled(HostboxError): code = "feature_disabled"
class MissingKey(HostboxError): code = "missing_key"
class InvalidKey(HostboxError): code = "invalid_key"
class InvalidTicket(HostboxError): code = "invalid_ticket"
class PermissionDenied(HostboxError): code = "permission_denied"
class NotFound(HostboxError): code = "not_found"
class MissingParent(HostboxError): code = "missing_parent"
class OperationConflict(HostboxError): code = "operation_conflict"
class IdempotencyConflict(HostboxError): code = "idempotency_conflict"
class MachineNotRunning(HostboxError): code = "machine_not_running"
class MachineNotStopped(HostboxError): code = "machine_not_stopped"
class DeleteConfirmationRequired(HostboxError):
    code = "delete_confirmation_required"
class NameTaken(HostboxError): code = "name_taken"
class UnsupportedOnRuntime(HostboxError): code = "unsupported_on_runtime"
class DesktopNotRunning(HostboxError): code = "desktop_not_running"
class ControlHeld(HostboxError): code = "control_held"
class NotAFile(HostboxError): code = "not_a_file"
class TooLarge(HostboxError): code = "too_large"
class QuotaExceeded(HostboxError): code = "quota_exceeded"
class ConcurrencyLimit(HostboxError): code = "concurrency_limit"
class Internal(HostboxError): code = "internal"
class NoCapacity(HostboxError): code = "no_capacity"
class HostUnavailable(HostboxError): code = "host_unavailable"
class NoSpace(HostboxError): code = "no_space"
class Superseded(HostboxError): code = "superseded"
class StartFailed(HostboxError): code = "start_failed"
class ResumeFailed(HostboxError): code = "resume_failed"
class SuspendFailed(HostboxError): code = "suspend_failed"
class DiskFailed(HostboxError): code = "disk_failed"
class EgressFailed(HostboxError): code = "egress_failed"


BY_CODE = {kind.code: kind for kind in HostboxError.__subclasses__()}


def raised(error: dict, status: int | None = None) -> HostboxError:
    """A code this version does not know is still a HostboxError, with its code."""
    return BY_CODE.get(error.get("code", ""), HostboxError)(error, status)
