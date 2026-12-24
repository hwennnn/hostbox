"""Manage background jobs through the guest's job helper."""

from base64 import b64decode
from codecs import getincrementaldecoder
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from time import monotonic, sleep
from uuid import uuid4

from hostbox.client.client import Client, HostboxError, made_here

POLL_SECONDS = 2
LONGEST_HELD = 2**20
REFUSALS = {
    44: ("not_found", 404, "no job here by that id: list the machine's jobs"),
    45: ("bad_request", 400, "signal is not one this machine knows"),
}


def helper(client: Client, machine: str, *words: str, **settings: object) -> str:
    done = client.exec(machine, {"argv": ["hostbox-job", *words]} | settings)
    code = done["exitCode"]
    if code == 0:
        return done["stdout"]
    name, status, said = REFUSALS.get(
        code, ("internal", None, f"hostbox-job exited {code}: {done['stderr']}")
    )
    raise HostboxError(made_here(name, said, False), status)


def job_of(line: str) -> dict:
    id, status = line.split()
    return {"id": id, "status": status}


def start(client: Client, machine: str, command: dict, **settings: object) -> dict:
    """Retries a lost answer, which is safe: the helper starts an id only once."""
    if bool(command.get("cmd")) == bool(command.get("argv")):
        said = "set exactly one of cmd and argv"
        raise HostboxError(made_here("bad_request", said, False), 400)
    id = f"job_{uuid4().hex[:12]}"
    argv = command.get("argv") or ["bash", "-lc", "--", command["cmd"]]
    words = ("start", id, "--", *argv)
    try:
        return job_of(helper(client, machine, *words, **settings))
    except HostboxError as error:
        if error.code != "host_unavailable":
            raise
    return job_of(helper(client, machine, *words, **settings))


def listed(client: Client, machine: str) -> dict:
    return {"jobs": [job_of(x) for x in helper(client, machine, "ls").splitlines()]}


def status(client: Client, machine: str, job: str) -> dict:
    return job_of(helper(client, machine, "status", job))


def logs(client: Client, machine: str, job: str, tail: int = 200) -> dict:
    return {"id": job, "log": helper(client, machine, "logs", job, str(tail))}


def kill(client: Client, machine: str, job: str, signal: str = "TERM") -> dict:
    return job_of(helper(client, machine, "kill", job, signal))


@contextmanager
def leased(client: Client, machine: str) -> Iterator[Callable[[], object]]:
    lease = f"job-{uuid4().hex}"
    try:
        yield lambda: client.hold_lease(machine, lease)
    finally:
        with suppress(HostboxError):
            client.release_lease(machine, lease)


def wait(client: Client, machine: str, job: str, seconds: float | None = None) -> dict:
    deadline = None if seconds is None else monotonic() + seconds
    with leased(client, machine) as renew:
        while True:
            renew()
            now = status(client, machine, job)
            late = deadline is not None and monotonic() >= deadline
            if now["status"] != "running" or late:
                return now
            left = POLL_SECONDS if deadline is None else deadline - monotonic()
            sleep(max(0.0, min(POLL_SECONDS, left)))


def follow(client: Client, machine: str, job: str, show: Callable) -> dict:
    """A part line waits for its end, unless it is too long to hold."""
    place, held = 1, b""
    decoder = getincrementaldecoder("utf-8")("replace")
    with leased(client, machine) as renew:
        while True:
            renew()
            now = status(client, machine, job)
            over = now["status"] != "running"
            page = b64decode(helper(client, machine, "logs", job, f"+{place}"))
            place += len(page)
            held += page
            cut = held.rfind(b"\n") + 1 if len(held) < LONGEST_HELD else len(held)
            show(decoder.decode(held[:cut]))
            held = held[cut:]
            if over and not page:
                show(decoder.decode(held, final=True))
                return now
            if not over:
                sleep(POLL_SECONDS)
