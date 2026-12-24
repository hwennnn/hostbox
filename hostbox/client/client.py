"""Send HTTP requests, decode event streams and handle API errors."""

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from errno import ECONNREFUSED
from math import ceil
from random import uniform
from threading import Lock
from time import monotonic, sleep
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

from hostbox.dirs import Dirs, dirs
from hostbox.lock import holder

DEFAULT_URL = "http://127.0.0.1:8817"
LOOPBACK_NAMES = ("127.0.0.1", "localhost")
RETRY_BUDGET_SECONDS = 5
FIRST_BACKOFF_SECONDS = 0.1
LONG_POLL_SECONDS = 25
# A timeout: seconds for each read, write, and connect, or (seconds, connect).
TIMEOUT = (LONG_POLL_SECONDS + 10, 5)
PAGE_SIZE = 200
EXEC_SECONDS = 60
EXEC_MARGIN_SECONDS = 30
EVENT_TIMEOUT = (45, 5)
PING_TIMEOUT = (5, 5)
TRANSFER_TIMEOUT = (300, 5)
# The guest's hostbox-desktop stop gets the runtime's SCREEN_SECONDS.
DESKTOP_STOP_SECONDS = 70
# What h11, under httpx, takes as a header's value.
HEADER_VALUE = re.compile(rb"(?:[^\x00\s]+(?:[ \t]+[^\x00\s]+)*)?")
REFUSED_HEADER = "the token or a header has a character HTTP refuses"
# The paths the plain path sends as httpx would, unchanged: unreserved characters
# and escapes, in segments that are neither empty nor "." or "..".
PLAIN_PATH = re.compile(r"(?:/(?!\.\.?(?:/|$))(?:[\w.~-]|%[\dA-Fa-f]{2})+)*/?", re.A)
# A dotted IPv4 address httpx takes, or a name with a letter that it leaves alone.
OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
PLAIN_HOST = re.compile(
    rf"(?:{OCTET}\.){{3}}{OCTET}|(?=[\d.-]*[a-z])[a-z\d-]+(?:\.[a-z\d-]+)*\.?", re.ASCII
)
CODINGS = ("gzip", "deflate")  # what httpx decodes, without brotli or zstandard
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


def refused(status: int, body: bytes) -> HostboxError:
    try:
        return HostboxError(json.loads(body)["error"], status)
    except (ValueError, KeyError, TypeError):
        said = f"HTTP {status} with no error body"
        return HostboxError(made_here("internal", said, False), status)


def refused_connect(cause: BaseException | None) -> bool:
    while cause is not None:
        if isinstance(cause, OSError) and cause.errno == ECONNREFUSED:
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def plain_shape(url: str, transport=None):
    """The parts of an address the plain path speaks to as httpx would, else None:
    http://, no user, query, or fragment, and a host and path httpx leaves as they
    are. httpx is made with trust_env=False, so neither reads a proxy's variable."""
    if transport is not None or not url.isascii() or not url.isprintable():
        return None
    if any(mark in url for mark in " ?#@"):
        return None
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 raises for a port that is not one
    except ValueError:
        return None
    host = PLAIN_HOST.fullmatch(parts.hostname or "")
    path = PLAIN_PATH.fullmatch(parts.path)
    return parts if parts.scheme == "http" and host and path else None


def undecodable(said: str) -> HostboxError:
    error = made_here("internal", f"hostboxd's answer did not decode: {said}", False)
    return HostboxError(error)


def decoded(body: bytes, coding: str | None) -> bytes:
    """The body as httpx decodes it; a coding httpx passes on undecoded is refused."""
    for one in reversed(unread(coding)):
        import zlib

        try:
            if one == "deflate":
                try:
                    body = zlib.decompressobj().decompress(body)
                    continue
                except zlib.error:
                    pass
            wbits = zlib.MAX_WBITS | 16 if one == "gzip" else -zlib.MAX_WBITS
            unpacked = zlib.decompressobj(wbits)
            body = unpacked.decompress(body) + unpacked.flush()
        except zlib.error as cause:
            raise undecodable(str(cause)) from None
    return body


def unread(coding: str | None, known: str = ", ".join(CODINGS)) -> list[str]:
    """The codings to undo, last applied last. One outside `known`, what this side
    can undo, which for httpx is what it asked for, is refused."""
    said = [one.strip().lower() for one in (coding or "").split(",")]
    can = {one.strip().lower() for one in known.split(",")} | {"", "identity"}
    if left := [one for one in said if one not in can]:
        raise undecodable(f"Content-Encoding {', '.join(left)}")
    return [one for one in said if one in CODINGS]


def timed(timeout) -> tuple[float, float]:
    return (timeout, timeout) if isinstance(timeout, int | float) else timeout


def query(params: dict | None) -> str:
    """The query httpx would send for these params."""
    said = {True: "true", False: "false", None: ""}
    pairs = [
        (key, said.get(one, one) if isinstance(one, bool | None) else str(one))
        for key, value in (params or {}).items()
        for one in (value if isinstance(value, list | tuple) else [value])
    ]
    return urlencode(pairs)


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


def plain_loopback(url: str) -> bool:
    """Only a local address with a port, safe to repeat without exposing secrets."""
    match = re.fullmatch(r"http://(?:127[.]0[.]0[.]1|localhost):([0-9]{1,5})/?", url)
    return bool(match and 0 < int(match[1]) <= 65535)


def local_endpoint(requested: str = "", *, required: bool = False) -> str | None:
    """Only the running daemon's recorded numeric loopback endpoint may get its key."""
    found = daemon_identity(dirs(), requested, required=required)
    return found[0] if found else None


def daemon_identity(
    where: Dirs, requested: str = "", *, required: bool = False
) -> tuple[str, int, int, int] | None:
    from hostbox.dirs import INSTALL

    run = where.run
    try:
        record, lock = run / "hostboxd.url", run / "hostboxd.pid"
        owner = where.config.stat().st_uid
        for path in (where.config, run, record, lock):
            info = path.lstat()
            if info.st_uid != owner or info.st_mode & 0o022 or path.is_symlink():
                return None
        if not record.is_file() or not lock.is_file():
            return None
        pid = holder(lock)
        # A new daemon takes the lock before it binds and publishes its port.
        stamp = lock.stat()
        if not pid or not 0 < pid < 2**31:
            return None
        if record.stat().st_mtime_ns < stamp.st_mtime_ns:
            return None
        address = record.read_text().strip()
        if not plain_loopback(address) or not address.startswith("http://127.0.0.1:"):
            return None
        if requested and (
            not plain_loopback(requested)
            or urlsplit(requested).port != urlsplit(address).port
        ):
            return None
        binding = run / "hostboxd.identity"
        try:
            info = binding.lstat()
        except FileNotFoundError:
            # Older daemons have no binding. Only conventional directory pairs
            # establish a relationship without one.
            installed = (where.config, run) == (INSTALL.config, INSTALL.run)
            if where.config != run and not installed:
                return None
        else:
            if (info.st_uid != owner or info.st_mode & 0o022 or binding.is_symlink()
                    or not binding.is_file() or info.st_mtime_ns < stamp.st_mtime_ns
                    or binding.read_text() != where.binding(pid, address)):
                return None
        if holder(lock) != pid:
            return None
        now = lock.stat()
        if (now.st_ino, now.st_mtime_ns) != (stamp.st_ino, stamp.st_mtime_ns):
            return None
        return address, pid, stamp.st_ino, stamp.st_mtime_ns
    except PermissionError as why:
        if required:
            raise uncertain(denied=True) from why
        return None
    except (OSError, ValueError):
        return None


def own_url() -> str:
    return local_endpoint() or DEFAULT_URL


def uncertain(*, denied=False) -> HostboxError:
    said = (
        "cannot verify the local hostboxd. Check the host selection and service. "
        "If the runtime directory is private, use hostbox connect ssh://USER@ADDR "
        "with a trusted SSH login that can run sudo hostbox pair on the host"
    )
    if denied:
        return HostboxError(made_here("permission_denied", said, False), 403)
    return HostboxError(made_here("bad_request", said, False), 400)


def backoff(attempt: int) -> float:
    return FIRST_BACKOFF_SECONDS * 2**attempt * uniform(0.5, 1)


class HostKeyRefused(ConnectionError):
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
        self.headers = dict(headers or {})
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        if (parts := urlsplit(url)).hostname in LOOPBACK_NAMES:
            self.headers.setdefault("Host", f"127.0.0.1:{parts.port or 80}")
        # An http:// address with no transport of its own is spoken to through
        # http.client: importing httpx, and what it imports, takes 30 ms.
        # The plain path takes only the addresses it is proved equal to httpx on.
        self.plain = plain_shape(url, transport)
        self.transport, self.made, self.making = transport, None, Lock()

    @property
    def _http(self):
        """httpx, for TLS, a tunnel, a stream, or an upload."""
        with self.making:  # hostbox mcp calls tools from more than one thread
            if self.made is None:
                import httpx

                verify = True
                # An http:// address speaks no TLS, so it reads no CA bundle, 8 ms:
                # this context trusts nothing, and refuses any TLS asked of it.
                if self.plain:
                    import ssl

                    verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                self.made = httpx.Client(
                    base_url=self.url, headers=self.headers, transport=self.transport,
                    timeout=as_httpx(TIMEOUT), trust_env=False, verify=verify,
                )  # fmt: skip
            return self.made

    def close(self) -> None:
        if self.made is not None:
            self.made.close()

    @classmethod
    def from_env(cls, *, local: bool = False) -> "Client":
        given = os.environ.get("HOSTBOX_TOKEN", "").strip()
        url = os.environ.get("HOSTBOX_URL", "")
        if given and not local:
            client = cls(url or DEFAULT_URL, given)
            client.sent = "env"
            return client
        identity = daemon_identity(dirs(), url, required=True)
        endpoint = identity[0] if identity else None
        if not endpoint and (local or (url and not plain_loopback(url))):
            raise uncertain()
        kept = stored_token() if endpoint and not given else None
        if kept and daemon_identity(dirs(), url) != identity:
            raise uncertain()
        if local and not (given or kept):
            raise HostboxError(made_here("missing_key", "no local token", False), 403)
        client = cls(endpoint or url or DEFAULT_URL, given or kept)
        client.sent = "env" if given else "owner" if kept else None
        return client

    def _once(self, method: str, path: str, safe: bool, **sent) -> dict:
        if self.plain and "content" not in sent and PLAIN_PATH.fullmatch(path):
            status, kind, body = self._plainly(method, path, safe, **sent)
        else:
            status, kind, body = self._through_httpx(method, path, safe, **sent)
        if status == NO_CONTENT:
            return {}
        if kind == "image/png":
            return body
        if 200 <= status < 300:
            return json.loads(body)  # a ValueError says it is not hostboxd's answer
        raise refused(status, body)

    def _through_httpx(self, method: str, path: str, safe: bool, **sent):
        import httpx

        given = sent.get("timeout")
        sent["timeout"] = as_httpx(TIMEOUT if given is None else given)
        try:
            response = self._http.request(method, path, **sent)
        except httpx.LocalProtocolError:
            error = made_here("bad_request", REFUSED_HEADER, False)
            raise HostboxError(error, 400) from None
        except httpx.DecodingError as cause:
            raise undecodable(str(cause)) from None
        except UnicodeEncodeError:  # raised as the request is built, before it goes
            raise not_text() from None
        except (httpx.TransportError, ConnectionError) as cause:
            raise self.unreached(cause, safe) from cause
        asked = response.request.headers.get("accept-encoding", "")
        unread(response.headers.get("content-encoding"), asked)  # httpx undid those
        kind = response.headers.get("content-type")
        return response.status_code, kind, response.content

    def _plainly(
        self, method: str, path: str, safe: bool, json=None, params=None,
        headers=None, timeout=None,
    ) -> tuple[int, str | None, bytes]:  # fmt: skip
        from http.client import HTTPConnection, HTTPException

        sent = self.headers | (headers or {})
        try:
            for value in sent.values():
                if not HEADER_VALUE.fullmatch(value.encode("ascii")):
                    error = made_here("bad_request", REFUSED_HEADER, False)
                    raise HostboxError(error, 400)
            if body := None if json is None else dumped(json):
                sent["Content-Type"] = "application/json"
            target = self.plain.path.rstrip("/") + path
            target += f"?{asked}" if (asked := query(params)) else ""
        except UnicodeEncodeError:
            raise not_text() from None
        seconds, connect = timed(TIMEOUT if timeout is None else timeout)
        where = self.plain.hostname, self.plain.port or 80
        # A connection of its own each time, closed after: none is used again, so
        # none goes stale, and a request goes twice only as request() resends it.
        place = HTTPConnection(*where, timeout=connect)
        try:
            place.connect()
            place.sock.settimeout(seconds)
            place.request(method, target, body, sent)
            response = place.getresponse()
            while 101 < response.status < 200:  # 103 from a proxy: not the answer
                response.headers = response.msg = None
                response.begin()
            status, kind = response.status, response.getheader("content-type")
            coding, body = response.getheader("content-encoding"), response.read()
        except (OSError, HTTPException) as cause:
            raise self.unreached(cause, safe) from cause
        finally:
            place.close()
        return status, kind, decoded(body, coding)

    def stopped(self, cause: BaseException | None) -> HostboxError | None:
        """Nothing on the Mac listens on the port while its virtual machine is stopped,
        so a refused connect names it, and nothing reached hostboxd."""
        if self.lima and refused_connect(cause):
            said = f"the virtual machine {self.lima} is stopped: {UP}"
            return HostboxError(made_here("host_unavailable", said, False))
        return None

    def unreached(self, cause: Exception, safe: bool) -> HostboxError:
        if isinstance(cause, HostKeyRefused):
            said = f"cannot reach hostboxd in the virtual machine: {cause}"
            return HostboxError(made_here("host_unavailable", said, False))
        died = f" in the virtual machine {self.lima}, which may have died: {UP} again"
        said = f"cannot reach hostboxd at {self.url}{died if self.lima else ''}"
        # Nothing took the connection, so nothing was sent, and nothing ran.
        again = safe or refused_connect(cause)
        error = made_here("host_unavailable", f"{said} ({cause})", again)
        return self.stopped(cause) or HostboxError(error)

    def lost(self, cause: Exception, what: str, again: bool) -> HostboxError:
        if refused_connect(cause):
            return self.unreached(cause, again)
        said = f"lost hostboxd at {self.url}; {what} ({cause})"
        error = made_here("host_unavailable", said, again)
        return self.stopped(cause) or HostboxError(error)

    def request(
        self, method: str, path: str, *, body: dict | None = None,
        params: dict | None = None, key: str | None = None, confirm: str | None = None,
        budget: float = RETRY_BUDGET_SECONDS, timeout=None, revision: int | None = None,
    ) -> dict:  # fmt: skip
        headers = {"Idempotency-Key": key} if key else {}
        if confirm:
            headers["X-Confirm-Delete"] = confirm
        if revision is not None:
            headers["If-Match"] = str(revision)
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
        self.headers["Authorization"] = f"Bearer {token}"
        if self.made is not None:
            self.made.headers["Authorization"] = f"Bearer {token}"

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

    def machine_egress(self, machine: str) -> dict:
        return self.request("GET", f"{machine_path(machine)}/egress")

    def wait_events(
        self, after: int | None, machine: str | None, seconds: float
    ) -> dict:
        sent = {
            "headers": {} if after is None else {"Last-Event-ID": str(after)},
            "params": {"machineId": machine} if machine else None,
            "timeout": as_httpx(PING_TIMEOUT),
        }  # fmt: skip
        deadline, found, last = monotonic() + seconds, [], after
        try:
            with self._http.stream("GET", "/v1/events/stream", **sent) as response:
                if not response.is_success:
                    raise refused(response.status_code, response.read())
                for line in response.iter_lines():
                    if line.startswith("id: "):
                        last = int(line.removeprefix("id: "))
                    elif line.startswith("data: "):
                        found.append(json.loads(line.removeprefix("data: ")))
                    elif line == ": ping" and (found or monotonic() >= deadline):
                        break
        except (httpx_module().TransportError, ConnectionError) as cause:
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

    def audit(self, token=None, since=None, until=None) -> list[dict]:
        """What tokens did, oldest first."""
        asked = {"token": token, "since": since, "until": until}
        return self._every("entries", "/v1/audit", asked)[::-1]

    def create(self, body: dict, key: str | None = None) -> dict:
        return self.request("POST", "/v1/machines", body=body, key=key or new_key())

    def update(
        self, machine: str, body: dict, key: str | None = None,
        revision: int | None = None,
    ) -> dict:  # fmt: skip
        path, key = machine_path(machine), key or new_key()
        return self.request("PATCH", path, body=body, key=key, revision=revision)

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
            timeout=(seconds, 5),
        )  # fmt: skip

    def exec_events(self, machine: str, body: dict) -> Iterator[tuple[str, dict]]:
        path, headers = f"{machine_path(machine)}/exec", {"Accept": "text/event-stream"}
        sent = {"json": body, "headers": headers, "timeout": as_httpx(EVENT_TIMEOUT)}
        try:
            with self._http.stream("POST", path, **sent) as response:
                if not response.is_success:
                    raise refused(response.status_code, response.read())
                yield from events(response.iter_lines())
        except UnicodeEncodeError:
            raise not_text() from None
        except (httpx_module().TransportError, ConnectionError) as cause:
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
        sent = {"params": {"path": path}, "timeout": as_httpx(TRANSFER_TIMEOUT)}
        try:
            with self._http.stream("GET", address, **sent) as response:
                if not response.is_success:
                    raise refused(response.status_code, response.read())
                yield response.iter_bytes()
        except UnicodeEncodeError:
            raise not_text() from None
        except (httpx_module().TransportError, ConnectionError) as cause:
            raise self.lost(cause, "the file did not come whole", True) from cause

    def hold_lease(
        self, machine: str, lease: str, ttl_seconds: int | None = None
    ) -> dict:
        body = None if ttl_seconds is None else {"ttlSeconds": ttl_seconds}
        return self.request("PUT", lease_path(machine, lease), body=body)

    def release_lease(self, machine: str, lease: str) -> None:
        self.request("DELETE", lease_path(machine, lease))

    def desktop(self, machine: str, body: dict) -> dict:
        stopping, waits = body.get("action") == "stop", body.get("waitSeconds", 0)
        timeout = (DESKTOP_STOP_SECONDS + EXEC_MARGIN_SECONDS, 5) if stopping else None
        timeout = (waits + EXEC_MARGIN_SECONDS, 5) if waits else timeout
        path = f"{machine_path(machine)}/desktop"
        return self.request("POST", path, body=body, timeout=timeout)

    def desktop_action(self, machine: str, body: dict) -> dict:
        path = f"{machine_path(machine)}/desktop/actions"
        return self.request("POST", path, body=body)

    def desktop_view(self, machine: str) -> dict:
        return self.request("POST", f"{machine_path(machine)}/desktop/view")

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


def httpx_module():
    import httpx

    return httpx


def as_httpx(timeout):
    seconds, connect = timed(timeout)
    return httpx_module().Timeout(seconds, connect=connect)


def dumped(body) -> bytes:
    """As httpx writes a JSON body."""
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return text.encode()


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
