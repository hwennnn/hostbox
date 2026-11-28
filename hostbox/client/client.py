import json
import os
import ssl
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from errno import ECONNREFUSED
from math import ceil
from random import uniform
from time import monotonic, sleep
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx

from hostbox.dirs import dirs

DEFAULT_URL = "http://127.0.0.1:8817"
LOOPBACK_NAMES = ("127.0.0.1", "localhost")
RETRY_BUDGET_SECONDS = 5
FIRST_BACKOFF_SECONDS = 0.1
LONG_POLL_SECONDS = 25
TIMEOUT = httpx.Timeout(LONG_POLL_SECONDS + 10, connect=5)
PAGE_SIZE = 200
EXEC_SECONDS = 60
EXEC_MARGIN_SECONDS = 30
EVENT_TIMEOUT = httpx.Timeout(45, connect=5)
PING_TIMEOUT = httpx.Timeout(5, connect=5)
TRANSFER_TIMEOUT = httpx.Timeout(300, connect=5)
ENDED = ("succeeded", "failed")
UP = "hostbox up starts it"
NO_CONTENT = 204


class HostboxError(Exception):
    def __init__(self, error: dict, status: int | None = None) -> None:
        super().__init__(error["message"])
        self.error, self.status = error, status
        self.code, self.message = error["code"], error["message"]
        self.retryable = error["retryable"]


def made_here(code: str, message: str, retryable: bool) -> dict:
    return {
        "code": code, "message": message, "requestId": None, "retryable": retryable,
        "retryAfterSeconds": None, "operationId": None,
    }  # fmt: skip


NOT_TEXT = "an argument or value is not UTF-8 text, and hostboxd takes only UTF-8 text"


def not_text() -> HostboxError:
    return HostboxError(made_here("bad_request", NOT_TEXT, False), 400)


def quoted(part: str) -> str:
    try:
        return quote(part, safe="")
    except UnicodeEncodeError:
        raise not_text() from None


def refused(response: httpx.Response) -> HostboxError:
    try:
        return HostboxError(response.json()["error"], response.status_code)
    except (ValueError, KeyError, TypeError):
        said = f"HTTP {response.status_code} with no error body"
        return HostboxError(made_here("internal", said, False), response.status_code)


def events(lines: Iterable[str]) -> Iterator[tuple[str, dict]]:
    name = ""
    for line in lines:
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data = json.loads(line.removeprefix("data: "))
            if name == "error":
                raise HostboxError(data["error"])
            yield name, data


def stored_token() -> str | None:
    file = dirs().config / "token"
    try:
        return file.read_text().strip()
    except FileNotFoundError:
        return None
    except PermissionError as why:
        said = (
            f"cannot read {file}: join the hostbox group, then start a new login "
            "or use sg hostbox, or set HOSTBOX_HOST to a host saved with "
            "hostbox connect"
        )
        raise HostboxError(made_here("permission_denied", said, False), 403) from why


def backoff(attempt: int) -> float:
    return FIRST_BACKOFF_SECONDS * 2**attempt * uniform(0.5, 1)


class HostKeyRefused(httpx.ConnectError):
    """ssh refused a Mac's virtual machine's host key: the message names what next."""


class Client:
    def __init__(
        self, url: str, token: str | None, transport=None, headers: dict | None = None
    ) -> None:
        self.url, self.token, self.tunneled = url, token, transport is not None
        self.lima: str | None = None
        self.address: str | None = None
        # Where the token it sends came from: "env", "saved", or "owner".
        self.sent: str | None = None
        # Given a refusal no retry answers; True sends the request once more.
        self.on_refusal: Callable[[HostboxError], bool] | None = None
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if (parts := urlsplit(url)).hostname in LOOPBACK_NAMES:
            headers["Host"] = f"127.0.0.1:{parts.port or 80}"
        # An http:// address speaks no TLS, so it reads no CA bundle, 8 ms: this
        # context trusts nothing, and would refuse any TLS asked of it.
        plain = transport is None and parts.scheme == "http"
        self._http = httpx.Client(
            base_url=url, headers=headers, timeout=TIMEOUT, transport=transport,
            trust_env=False, verify=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT) if plain
            else True,
        )  # fmt: skip

    def close(self) -> None:
        self._http.close()

    @classmethod
    def from_env(cls) -> "Client":
        given, url = os.environ.get("HOSTBOX_TOKEN", "").strip(), "HOSTBOX_URL"
        kept = None if given else stored_token()
        client = cls(os.environ.get(url, DEFAULT_URL), given or kept)
        client.sent = "env" if given else "owner" if kept else None
        return client

    def _once(self, method: str, path: str, safe: bool, **sent) -> dict:
        try:
            response = self._http.request(method, path, **sent)
        except httpx.LocalProtocolError:
            said = "the token or a header has a character HTTP refuses"
            raise HostboxError(made_here("bad_request", said, False), 400) from None
        except UnicodeEncodeError:  # raised as the request is built, before it goes
            raise not_text() from None
        except httpx.TransportError as cause:
            raise self.unreached(cause, safe) from cause
        if response.status_code == NO_CONTENT:
            return {}
        if response.headers.get("content-type") == "image/png":
            return response.content
        if response.is_success:
            return response.json()
        raise refused(response)

    def stopped(self, cause: BaseException | None) -> HostboxError | None:
        """Nothing on the Mac listens on the port while its virtual machine is stopped,
        so a refused connect names it, and nothing reached hostboxd."""
        while self.lima and cause is not None:
            if isinstance(cause, OSError) and cause.errno == ECONNREFUSED:
                said = f"the virtual machine {self.lima} is stopped: {UP}"
                return HostboxError(made_here("host_unavailable", said, False))
            cause = cause.__cause__ or cause.__context__
        return None

    def unreached(self, cause: httpx.TransportError, safe: bool) -> HostboxError:
        if isinstance(cause, HostKeyRefused):
            said = f"cannot reach hostboxd in the virtual machine: {cause}"
            return HostboxError(made_here("host_unavailable", said, False))
        died = f" in the virtual machine {self.lima}, which may have died: {UP} again"
        hint = died if self.lima else "; is it up?"
        said = f"cannot reach hostboxd at {self.url}{hint} ({cause})"
        error = made_here("host_unavailable", said, safe)
        return self.stopped(cause) or HostboxError(error)

    def lost(self, cause: httpx.TransportError, what: str, again: bool) -> HostboxError:
        said = f"lost hostboxd at {self.url}; {what} ({cause})"
        error = made_here("host_unavailable", said, again)
        return self.stopped(cause) or HostboxError(error)

    def request(
        self, method: str, path: str, *, body: dict | None = None,
        params: dict | None = None, key: str | None = None, confirm: str | None = None,
        budget: float = RETRY_BUDGET_SECONDS, timeout=httpx.USE_CLIENT_DEFAULT,
    ) -> dict:  # fmt: skip
        headers = {"Idempotency-Key": key} if key else {}
        if confirm:
            headers["X-Confirm-Delete"] = confirm
        safe, attempt = method == "GET" or key is not None, 0
        deadline = monotonic() + budget
        while True:
            try:
                return self._once(
                    method, path, safe, json=body, params=params, headers=headers,
                    timeout=timeout,
                )  # fmt: skip
            except HostboxError as error:
                delay = error.error["retryAfterSeconds"] or backoff(attempt)
                if not (safe and error.retryable) or monotonic() + delay > deadline:
                    if self.on_refusal and self.on_refusal(error):
                        continue
                    raise
            sleep(delay)
            attempt += 1

    def _every(self, name: str, path: str, params: dict, last=None) -> list[dict]:
        rows, asked = [], {k: v for k, v in params.items() if v} | {"limit": PAGE_SIZE}
        while True:
            page = self.request("GET", path, params=asked)
            rows += page[name]
            if not page["nextCursor"]:
                (last if last is not None else {}).update(page)
                return rows
            asked["cursor"] = page["nextCursor"]

    def healthz(self) -> dict:
        return self.request("GET", "/healthz", budget=0)

    def host(self) -> dict:
        return self.request("GET", "/v1/host")

    def make_pair_code(self) -> dict:
        return self.request("POST", "/v1/admin/pair")

    def pair(self, code: str, machine: str | None = None) -> dict:
        body = {"code": code} | ({} if machine is None else {"machineId": machine})
        return self.request("POST", "/v1/pair", body=body)

    def use(self, token: str) -> None:
        self.token = token
        self._http.headers["Authorization"] = f"Bearer {token}"

    def create_token(self, body: dict) -> dict:
        return self.request("POST", "/v1/admin/tokens", body=body)

    def tokens(self) -> list[dict]:
        return self.request("GET", "/v1/admin/tokens")["tokens"]

    def made_by(self, ref: str) -> dict:
        return self.request("GET", "/v1/admin/tokens", params={"madeBy": ref})

    def revoke_token(self, token: str, stop: bool = False) -> dict:
        path = f"/v1/admin/tokens/{quoted(token)}"
        return self.request("DELETE", path, body={"stopMachines": stop})

    def pool(self) -> dict:
        return self.request("GET", "/v1/pool")

    def machine_metrics(self, machine: str, since: str | None = None) -> dict:
        asked = {"since": since} if since else None
        return self.request("GET", f"{machine_path(machine)}/metrics", params=asked)

    def wait_events(
        self, after: int | None, machine: str | None, seconds: float
    ) -> dict:
        sent = {
            "headers": {} if after is None else {"Last-Event-ID": str(after)},
            "params": {"machineId": machine} if machine else None,
            "timeout": PING_TIMEOUT,
        }  # fmt: skip
        deadline, found, last = monotonic() + seconds, [], after
        try:
            with self._http.stream("GET", "/v1/events/stream", **sent) as response:
                if not response.is_success:
                    response.read()
                    raise refused(response)
                for line in response.iter_lines():
                    if line.startswith("id: "):
                        last = int(line.removeprefix("id: "))
                    elif line.startswith("data: "):
                        found.append(json.loads(line.removeprefix("data: ")))
                    elif line == ": ping" and (found or monotonic() >= deadline):
                        break
        except httpx.TransportError as cause:
            raise self.lost(cause, "call again", True) from cause
        return {"events": found, "last": last}

    def machines(self, state=None, metadata=(), last=None) -> list[dict]:
        """`last` gets the last page, whose scope says whose machines these are."""
        labels = [f"{key}:{value}" for key, value in metadata]
        asked = {"state": state, "metadata": labels}
        return self._every("machines", "/v1/machines", asked, last)

    def machine(self, machine: str) -> dict:
        return self.request("GET", machine_path(machine))

    def operations(self, machine: str | None = None, state: str | None = None) -> list:
        asked = {"machineId": machine, "state": state}
        return self._every("operations", "/v1/operations", asked)

    def create(self, body: dict, key: str | None = None) -> dict:
        return self.request("POST", "/v1/machines", body=body, key=key or new_key())

    def update(self, machine: str, body: dict, key: str | None = None) -> dict:
        path = machine_path(machine)
        return self.request("PATCH", path, body=body, key=key or new_key())

    def act(
        self, machine: str, action: str, body: dict | None = None,
        key: str | None = None,
    ) -> dict:  # fmt: skip
        path = f"{machine_path(machine)}/{action}"
        return self.request("POST", path, body=body, key=key or new_key())

    def delete(self, machine: str, confirm: str, key: str | None = None) -> dict:
        path = machine_path(machine)
        return self.request("DELETE", path, confirm=confirm, key=key or new_key())

    def exec(self, machine: str, body: dict) -> dict:
        seconds = body.get("timeoutSeconds", EXEC_SECONDS) + EXEC_MARGIN_SECONDS
        return self.request(
            "POST", f"{machine_path(machine)}/exec", body=body,
            timeout=httpx.Timeout(seconds, connect=5),
        )  # fmt: skip

    def exec_events(self, machine: str, body: dict) -> Iterator[tuple[str, dict]]:
        path, headers = f"{machine_path(machine)}/exec", {"Accept": "text/event-stream"}
        sent = {"json": body, "headers": headers, "timeout": EVENT_TIMEOUT}
        try:
            with self._http.stream("POST", path, **sent) as response:
                if not response.is_success:
                    response.read()
                    raise refused(response)
                yield from events(response.iter_lines())
        except UnicodeEncodeError:
            raise not_text() from None
        except httpx.TransportError as cause:
            raise self.lost(cause, "the command may have run", False) from cause

    def files(self, machine: str, path: str | None = None) -> dict:
        asked = {"path": path} if path else None
        return self.request("GET", f"{machine_path(machine)}/files", params=asked)

    def write_file(
        self, machine: str, path: str, content, parents: bool = False,
        mode: str | None = None,
    ) -> dict:  # fmt: skip
        asked = {"path": path, "mode": mode, "parents": "true" if parents else None}
        return self._once(
            "PUT", f"{machine_path(machine)}/files", False, content=content,
            params={k: v for k, v in asked.items() if v}, timeout=TRANSFER_TIMEOUT,
        )  # fmt: skip

    @contextmanager
    def file_bytes(self, machine: str, path: str) -> Iterator[Iterator[bytes]]:
        address = f"{machine_path(machine)}/files/content"
        sent = {"params": {"path": path}, "timeout": TRANSFER_TIMEOUT}
        try:
            with self._http.stream("GET", address, **sent) as response:
                if not response.is_success:
                    response.read()
                    raise refused(response)
                yield response.iter_bytes()
        except UnicodeEncodeError:
            raise not_text() from None
        except httpx.TransportError as cause:
            raise self.lost(cause, "the file did not come whole", True) from cause

    def hold_lease(
        self, machine: str, lease: str, ttl_seconds: int | None = None
    ) -> dict:
        body = None if ttl_seconds is None else {"ttlSeconds": ttl_seconds}
        return self.request("PUT", lease_path(machine, lease), body=body)

    def release_lease(self, machine: str, lease: str) -> None:
        self.request("DELETE", lease_path(machine, lease))

    def desktop(self, machine: str, body: dict) -> dict:
        return self.request("POST", f"{machine_path(machine)}/desktop", body=body)

    def desktop_action(self, machine: str, body: dict) -> dict:
        path = f"{machine_path(machine)}/desktop/actions"
        return self.request("POST", path, body=body)

    def screenshot(self, machine: str) -> bytes:
        return self.request("GET", f"{machine_path(machine)}/desktop/screenshot")

    def reap(self) -> dict:
        return self.request("POST", "/v1/admin/reap")

    def gc(self, disks: bool = False, snapshots: bool = False, templates=False) -> dict:
        body = {"disks": disks, "snapshots": snapshots, "templates": templates}
        return self.request("POST", "/v1/admin/gc", body=body)

    def drain(self, resume: bool = False) -> dict:
        return self.request("POST", "/v1/admin/drain", body={"resume": resume})

    def save_snapshot(self, machine: str, name: str, key: str | None = None) -> dict:
        return self.act(machine, "snapshots", {"name": name}, key)

    def fork(
        self, machine: str, name: str, count: int = 1, key: str | None = None
    ) -> dict:
        return self.act(machine, "fork", {"name": name, "count": count}, key)

    def snapshots(self) -> list[dict]:
        return self.request("GET", "/v1/snapshots")["snapshots"]

    def snapshot(self, snapshot: str) -> dict:
        return self.request("GET", snapshot_path(snapshot))

    def delete_snapshot(
        self, snapshot: str, confirm: str, key: str | None = None
    ) -> dict:
        path = snapshot_path(snapshot)
        return self.request("DELETE", path, confirm=confirm, key=key or new_key())

    def put_secret(self, name: str, body: dict) -> dict:
        return self.request("PUT", secret_path(name), body=body)

    def secrets(self) -> list[dict]:
        return self.request("GET", "/v1/secrets")["secrets"]

    def delete_secret(self, name: str) -> dict:
        return self.request("DELETE", secret_path(name))

    def access(self, machine: str, port: int) -> dict:
        body = {"purpose": "port", "port": port}
        return self.request("POST", f"{machine_path(machine)}/access", body=body)

    def socket(self, path: str) -> tuple[str, dict]:
        """A loopback hostboxd is named as the Host it allows, on its port."""
        parts = urlsplit(self.url)
        if parts.hostname in LOOPBACK_NAMES:
            dial = {"host": parts.hostname, "port": parts.port or 80}
            return f"ws://127.0.0.1:{dial['port']}{path}", dial
        return f"ws{parts.scheme[4:]}://{parts.netloc}{path}", {}

    def wait(self, operation: dict, seconds: float | None = None) -> dict:
        deadline = None if seconds is None else monotonic() + seconds
        while operation["state"] not in ENDED:
            left = LONG_POLL_SECONDS if deadline is None else deadline - monotonic()
            if left <= 0:
                return operation
            wait = f"{ceil(min(left, LONG_POLL_SECONDS))}s"
            path = f"/v1/operations/{operation['id']}"
            operation = self.request("GET", path, params={"wait": wait})
        if operation["state"] == "failed":
            ids = {"requestId": None, "operationId": operation["id"]}
            raise HostboxError(operation["error"] | ids)
        return operation

    def settle(self, answer: dict, seconds: float | None = None) -> dict:
        if "machineId" not in answer:
            return answer
        operation = self.wait(answer, seconds)
        return operation.get("machine", operation)


def new_key() -> str:
    return f"hostbox-{uuid4()}"


def machine_path(machine: str) -> str:
    return f"/v1/machines/{quoted(machine)}"


def snapshot_path(snapshot: str) -> str:
    return f"/v1/snapshots/{quoted(snapshot)}"


def secret_path(name: str) -> str:
    return f"/v1/secrets/{quoted(name)}"


def lease_path(machine: str, lease: str) -> str:
    # httpx resolves a literal `..`, which would address the machine itself.
    escaped = quoted(lease).replace(".", "%2E")
    return f"{machine_path(machine)}/activity-leases/{escaped}"
