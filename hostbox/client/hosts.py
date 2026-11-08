import fcntl
import json
import os
import re
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from hostbox.client.client import DEFAULT_URL, Client, HostboxError, made_here
from hostbox.client.tunnel import Tunnel, parse_ssh

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def path_of(name: str) -> Path:
    if not NAME.fullmatch(name):
        said = f"{name!r} is not a host name; use letters, digits, dots, and dashes"
        raise HostboxError(made_here("bad_request", said, False), 400)
    return Path.home() / ".hostbox/hosts" / f"{name}.toml"


def load(name: str) -> dict:
    try:
        return tomllib.loads(path_of(name).read_text())
    except FileNotFoundError as cause:
        said = f"no host {name}; run hostbox connect first"
        raise HostboxError(made_here("not_found", said, False), 404) from cause


def folder() -> Path:
    hosts = Path.home() / ".hostbox/hosts"
    hosts.parent.mkdir(mode=0o700, exist_ok=True)
    hosts.mkdir(mode=0o700, exist_ok=True)
    return hosts


@contextmanager
def choosing() -> Iterator[None]:
    with (folder() / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(name: str, address: str, token: str, install_id: str) -> None:
    path = path_of(name)
    folder()
    fields = {"address": address, "token": token, "install_id": install_id}
    temporary = path.with_name(f".{name}.{os.getpid()}")
    made = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(made, "w") as file:
        file.writelines(f"{key} = {json.dumps(v)}\n" for key, v in fields.items())
    temporary.replace(path)


@contextmanager
def client_at(address: str, token: str | None = None) -> Iterator[Client]:
    if not address.startswith("ssh://"):
        yield Client(address, token)
        return
    tunnel = Tunnel(parse_ssh(address))
    try:
        yield Client(DEFAULT_URL, token, transport=tunnel)
    finally:
        tunnel.close()


@contextmanager
def reach(name: str | None) -> Iterator[Client]:
    if name is None:
        yield Client.from_env()
        return
    saved, given = load(name), os.environ.get("HOSTBOX_TOKEN", "").strip()
    token = given if given.startswith("hba_") else saved["token"]
    with client_at(saved["address"], token) as client:
        yield client
