"""Represent HTTP failures in the API's standard error format."""

from dataclasses import dataclass

from fastapi.responses import JSONResponse

from hostbox.domain.errors import HttpErrorCode as Http


@dataclass(eq=False)
class ApiError(Exception):
    code: Http
    message: str
    retryable: bool = False
    operation_id: str | None = None
    capability: str | None = None
    retry_after: int | None = None
    controller: str | None = None
    since: str | None = None

    def render(self, request_id: str) -> JSONResponse:
        extra = {"capability": self.capability} if self.capability else {}
        if self.controller:
            extra |= {"controller": self.controller, "since": self.since}
        wait = self.retry_after
        headers = {"Retry-After": str(wait)} if wait else None
        return JSONResponse({"error": extra | {
            "code": self.code, "message": self.message, "requestId": request_id,
            "retryable": self.retryable, "retryAfterSeconds": self.retry_after,
            "operationId": self.operation_id,
        }}, self.code.status, headers=headers)  # fmt: skip
