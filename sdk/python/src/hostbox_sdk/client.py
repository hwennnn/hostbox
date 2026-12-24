"""Translate between Python objects and the hostbox HTTP and streaming APIs."""

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, fields
from math import ceil, inf
from time import monotonic, sleep
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

import httpx

from .errors import HostboxError, raised

LONG_POLL_SECONDS = 25
Key = str | None
Seconds = float | None
SPELLED = {"memMib": "memMiB", "persistentDiskGib": "persistentDiskGiB"}


def camel(name: str) -> str:
    """Convert a Python field name to its API spelling, including MiB and GiB."""
    said = re.sub(r"_(.)", lambda m: m[1].upper(), name)
    return SPELLED.get(said, said)


def snake(kind: type, answer: dict[str, Any]) -> Any:
    """Build a result from known fields so newer servers can add fields safely."""
    names = {camel(f.name): f.name for f in fields(kind)}
    return kind(**{names[k]: v for k, v in answer.items() if k in names})


@dataclass(frozen=True)
class ExecResult:
    """Captured output and exit status of a completed command."""

    id: str
    stdout: str
    stderr: str
    exit_code: int
    signal: int | None
    timed_out: bool
    truncated: bool
    oom_killed: bool
    duration_ms: int


@dataclass(frozen=True)
class Exit:
    """Final event of a streamed command, after all output chunks."""

    id: str
    exit_code: int
    signal: int | None
    timed_out: bool
    oom_killed: bool
    duration_ms: int


@dataclass(frozen=True)
class Output:
    """One chunk from either standard output or standard error."""

    stream: Literal["stdout", "stderr"]
    data: str


def refused(response: httpx.Response) -> HostboxError:
    """Preserve the HTTP status and request ID even for a non-JSON response."""
    try:
        return raised(response.json()["error"], response.status_code)
    except (ValueError, KeyError, TypeError):
        said = {"message": f"HTTP {response.status_code} with no error body"}
        said["requestId"] = response.headers.get("x-request-id")
        return raised(said, response.status_code)


class _PollStream(httpx.SyncByteStream):
    """Check raw reads even when a decoder buffers several chunks."""

    def __init__(self, stream: httpx.SyncByteStream, remaining: Callable[[], float]):
        self.stream, self.remaining = stream, remaining

    def __iter__(self) -> Iterator[bytes]:
        self.remaining()
        for chunk in self.stream:
            self.remaining()
            yield chunk

    def close(self) -> None:
        self.stream.close()


class Hostbox:
    """Connect to one hostboxd, defaulting to HOSTBOX_URL and HOSTBOX_TOKEN."""

    def __init__(
        self, url: str | None = None, token: str | None = None, *,
        transport: httpx.BaseTransport | None = None, retry_seconds: float = 10,
    ) -> None:  # fmt: skip
        self.url = url or os.environ.get("HOSTBOX_URL") or "http://127.0.0.1:8817"
        token = token or os.environ.get("HOSTBOX_TOKEN", "").strip()
        self.retry_seconds = retry_seconds
        self.http = httpx.Client(
            base_url=self.url, transport=transport, trust_env=False,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=httpx.Timeout(LONG_POLL_SECONDS + 10, connect=5),
        )  # fmt: skip

    def __enter__(self) -> "Hostbox":
        return self

    def __exit__(self, *_: object) -> None:
        self.http.close()

    def send(
        self, method: str, path: str, key: Key = None, *,
        remaining: Callable[[], float] | None = None, **sent: Any,
    ):  # fmt: skip
        """Sends again only what cannot act twice: a read, a request under the same
        Idempotency-Key, a connection never made, or what hostboxd calls retryable."""
        if key:
            sent["headers"] = sent.get("headers", {}) | {"Idempotency-Key": key}
        attempt, deadline = 0, monotonic() + self.retry_seconds
        while True:
            left = remaining() if remaining else inf
            if remaining:
                sent["params"] = {"wait": f"{ceil(min(left, LONG_POLL_SECONDS))}s"}
                if left < inf:
                    limits = self.http.timeout.as_dict()
                    for phase, value in limits.items():
                        limits[phase] = left if value is None else min(value, left)
                    sent["timeout"] = httpx.Timeout(**limits)
            try:
                if remaining and left < inf:
                    with self.http.stream(method, path, **sent) as response:
                        response.stream = _PollStream(response.stream, remaining)
                        response.read()
                        remaining()
                else:
                    response = self.http.request(method, path, **sent)
                if response.is_success:
                    return response
                error = refused(response)
            except httpx.TransportError as cause:
                again = method == "GET" or key or isinstance(cause, httpx.ConnectError)
                said = f"cannot reach hostboxd at {self.url}: {cause}"
                gone = {"code": "host_unavailable", "message": said, "retryable": again}
                error = raised(gone)
            delay = error.retry_after_seconds or 0.1 * 2**attempt
            if remaining:
                delay = min(delay, remaining())
            if not error.retryable or monotonic() + delay > deadline:
                raise error
            sleep(delay)
            attempt += 1

    def operate(
        self, method: str, path: str, idempotency_key: str | None,
        timeout: float | None, **sent: Any,
    ) -> dict[str, Any]:  # fmt: skip
        """Submit a keyed request and wait for the operation to finish."""
        key = idempotency_key or f"hostbox-sdk-{uuid4()}"
        response = self.send(method, path, key, **sent)
        return self.wait(response.json(), response, timeout)

    def wait(
        self, operation: dict[str, Any], response: httpx.Response, timeout: Seconds,
        *, deadline: Seconds = None,
    ) -> dict[str, Any]:
        """Poll until completion or return an immediate machine response unchanged."""
        if "machineId" not in operation:
            return operation
        if deadline is None and timeout is not None:
            deadline = monotonic() + timeout

        def remaining() -> float:
            if deadline is None:
                return inf
            left = deadline - monotonic()
            if left <= 0:
                said = f"operation {operation['id']} is still {operation['state']}"
                raise TimeoutError(f"{said} after {timeout} seconds")
            return left

        while operation["state"] not in ("succeeded", "failed"):
            path = f"/v1/operations/{operation['id']}"
            response = self.send("GET", path, remaining=remaining)
            answer = response.json()
            remaining()
            operation = answer
        if operation["state"] == "failed":
            ids = {"operationId": operation["id"]}
            ids["requestId"] = response.headers.get("x-request-id")
            raise raised(operation["error"] | ids)
        return operation

    def create(
        self, *, idempotency_key: str | None = None, timeout: float | None = None,
        **asked: Any,
    ) -> "Machine":  # fmt: skip
        """Takes the create body's fields in snake case, such as `mem_mib`, and
        answers once the machine is ready: running, or stopped if asked for."""
        body = {camel(k): v for k, v in asked.items() if v is not None}
        made = self.operate("POST", "/v1/machines", idempotency_key, timeout, json=body)
        return Machine(self, made["machine"])

    def get(self, machine: str) -> "Machine":
        """Fetch a machine by name or ID, including its current state."""
        path = f"/v1/machines/{quote(machine, safe='')}"
        return Machine(self, self.send("GET", path).json())

    def list(
        self, state: str | None = None, metadata: dict[str, str] | None = None
    ) -> list["Machine"]:
        """Every machine, newest first: those with each label in `metadata`."""
        asked: dict[str, Any] = {"limit": 200} | ({"state": state} if state else {})
        asked["metadata"] = [f"{k}:{v}" for k, v in (metadata or {}).items()]
        found: list[Machine] = []
        while True:
            page = self.send("GET", "/v1/machines", params=asked).json()
            found += [Machine(self, row) for row in page["machines"]]
            if not page["nextCursor"]:
                return found
            asked["cursor"] = page["nextCursor"]

    def snapshot(self, snapshot: str) -> "Snapshot":
        """Look up a saved disk by name or ID."""
        path = f"/v1/snapshots/{quote(snapshot, safe='')}"
        return Snapshot(self.send("GET", path).json())


class Record:
    """Expose common fields while retaining the full API response in data."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    id = property(lambda self: self.data["id"])
    name = property(lambda self: self.data["name"])
    state = property(lambda self: self.data["state"])


class Snapshot(Record):
    """A copy of a stopped machine's disk, which a create starts from."""


class Machine(Record):
    """A handle whose data reflects the last fetch or lifecycle action."""

    def __init__(self, hostbox: Hostbox, data: dict[str, Any]) -> None:
        super().__init__(data)
        self.hostbox, self.path = hostbox, f"/v1/machines/{quote(data['id'], safe='')}"

    def act(self, action: str, key: Key, timeout: Seconds, **sent: Any) -> "Machine":
        """Wait for a lifecycle action and refresh this handle in place."""
        path = f"{self.path}/{action}"
        answer = self.hostbox.operate("POST", path, key, timeout, **sent)
        self.data = answer.get("machine", answer)
        return self

    def start(
        self, *, idempotency_key: Key = None, timeout: Seconds = None
    ) -> "Machine":
        """Start the machine and wait for it to be ready."""
        return self.act("start", idempotency_key, timeout)

    def stop(
        self, *, timeout_seconds: int | None = None, idempotency_key: Key = None,
        timeout: Seconds = None,
    ) -> "Machine":  # fmt: skip
        """Ends the processes and keeps the disk. `timeout_seconds` is the grace."""
        grace = None if timeout_seconds is None else {"timeoutSeconds": timeout_seconds}
        return self.act("stop", idempotency_key, timeout, json=grace)

    def suspend(
        self, *, idempotency_key: Key = None, timeout: Seconds = None
    ) -> "Machine":
        """Save the running guest so its processes can resume later."""
        return self.act("suspend", idempotency_key, timeout)

    def resume(
        self, *, idempotency_key: Key = None, timeout: Seconds = None
    ) -> "Machine":
        """Restore a suspended guest and wait for it to be ready."""
        return self.act("resume", idempotency_key, timeout)

    def delete(
        self, *, idempotency_key: str | None = None, timeout: float | None = None
    ) -> None:
        """Permanently remove this machine and its disk."""
        sure = {"headers": {"X-Confirm-Delete": self.id}}
        self.hostbox.operate("DELETE", self.path, idempotency_key, timeout, **sure)

    def exec(
        self, command: str | list[str], *, cwd: str | None = None,
        envs: dict[str, str] | None = None, stdin: str | None = None,
        timeout_seconds: int = 60,
    ) -> ExecResult:  # fmt: skip
        """Sent again only when nothing ran. A non-zero exit is a result, and
        `truncated` says when stdout or stderr passed 1 MiB and was cut."""
        body = exec_body(command, cwd, envs, stdin, timeout_seconds)
        late = httpx.Timeout(timeout_seconds + 30, connect=5)
        done = self.hostbox.send("POST", f"{self.path}/exec", json=body, timeout=late)
        return snake(ExecResult, done.json())

    def exec_stream(
        self, command: str | list[str], *, cwd: str | None = None,
        envs: dict[str, str] | None = None, stdin: str | None = None,
        timeout_seconds: int = 60,
    ) -> Iterator[Output | Exit]:  # fmt: skip
        """Yields the output as it comes, uncut, then one Exit. Sent once."""
        sent = {
            "json": exec_body(command, cwd, envs, stdin, timeout_seconds),
            "headers": {"Accept": "text/event-stream"},
            "timeout": httpx.Timeout(45, connect=5),
        }  # fmt: skip
        with self.hostbox.http.stream("POST", f"{self.path}/exec", **sent) as answer:
            if not answer.is_success:
                answer.read()
                raise refused(answer)
            event = ""
            for line in answer.iter_lines():
                event = line[7:] if line.startswith("event: ") else event
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    if event == "error":
                        raise raised(data["error"])
                    if event == "exit":
                        yield snake(Exit, data)
                        return
                    yield Output(event, data["data"])
        # The stream ended with no exit: what the command did is not known.
        said = "the exec stream ended before its exit; the command may still run"
        raise raised({"code": "host_unavailable", "message": said, "retryable": False})

    def read_file(self, path: str) -> bytes:
        """Read the complete guest file as bytes."""
        where = f"{self.path}/files/content"
        return self.hostbox.send("GET", where, params={"path": path}).content

    def write_file(
        self, path: str, data: bytes | str, *, parents: bool = False,
        mode: str | None = None,
    ) -> dict[str, Any]:  # fmt: skip
        """Writes the whole file or leaves the old one, and answers path and size."""
        asked = {"path": path, "parents": "true" if parents else None, "mode": mode}
        sent = {"params": {k: v for k, v in asked.items() if v}, "content": data}
        sent["timeout"] = httpx.Timeout(300, connect=5)
        return self.hostbox.send("PUT", f"{self.path}/files", **sent).json()

    def save_snapshot(
        self, name: str, *, idempotency_key: Key = None, timeout: Seconds = None
    ) -> Snapshot:
        """Copies a stopped machine's disk."""
        path, body = f"{self.path}/snapshots", {"name": name}
        saved = self.hostbox.operate("POST", path, idempotency_key, timeout, json=body)
        return self.hostbox.snapshot(saved["snapshotId"])

    def fork(
        self, name: str, count: int = 1, *, idempotency_key: Key = None,
        timeout: Seconds = None,
    ) -> list["Machine"]:  # fmt: skip
        """Copies a stopped machine into `name-1` to `name-N`, each stopped."""
        key = idempotency_key or f"hostbox-sdk-{uuid4()}"
        body = {"name": name, "count": count}
        began = self.hostbox.send("POST", f"{self.path}/fork", key, json=body)
        ops = began.json()["operations"]
        deadline = None if timeout is None else monotonic() + timeout
        ended = [self.hostbox.wait(op, began, timeout, deadline=deadline) for op in ops]
        return [Machine(self.hostbox, op["machine"]) for op in ended]


def exec_body(command, cwd, envs, stdin, timeout_seconds) -> dict[str, Any]:
    """Send a string as a shell command or a list as an argument vector."""
    body = {"cmd" if isinstance(command, str) else "argv": command, "cwd": cwd}
    body |= {"envs": envs, "stdin": stdin, "timeoutSeconds": timeout_seconds}
    return {k: v for k, v in body.items() if v is not None}
