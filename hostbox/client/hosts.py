import fcntl
import json
import os
import re
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from hostbox.client.client import (
    DEFAULT_URL,
    LOOPBACK_NAMES,
    Client,
    HostboxError,
    made_here,
    stored_token,
)
from hostbox.client.tunnel import HERE, Tunnel, parse_ssh

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
EXPLICIT = ("HOSTBOX_URL", "HOSTBOX_TOKEN")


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


def save(name: str, address: str, token: str, install_id: str, **more: str) -> None:
    path = path_of(name)
    folder()
    fields = {"address": address, "token": token, "install_id": install_id} | more
    temporary = path.with_name(f".{name}.{os.getpid()}")
    made = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(made, "w") as file:
        file.writelines(f"{key} = {json.dumps(v)}\n" for key, v in fields.items())
    temporary.replace(path)


def saved() -> list[str]:
    found = (Path.home() / ".hostbox/hosts").glob("*.toml")
    return sorted(p.stem for p in found if NAME.fullmatch(p.stem))


def default() -> str | None:
    names = saved()
    if len(names) == 1:
        return names[0]
    try:
        marked = (Path.home() / ".hostbox/hosts/.default").read_text().strip()
    except OSError:
        return None
    return marked if marked in names else None


def listing() -> list[dict]:
    marked = default()
    return [{"name": x, "address": address_of(x), "default": x == marked}
            for x in saved()]  # fmt: skip


def address_of(name: str) -> str | None:
    try:
        return load(name).get("address")
    except (ValueError, OSError):
        return None


def mark(name: str) -> None:
    """A reader between a truncate and a write would see no default, and a bare
    command would go to this machine's daemon: the mark is replaced whole."""
    load(name)
    marker = folder() / ".default"
    fresh = marker.with_name(f".default.{os.getpid()}")
    fresh.write_text(f"{name}\n")
    fresh.replace(marker)


def chosen(given: str | None) -> str | None:
    """A server named in the environment beats the default, so a token given
    for one never goes to a saved host."""
    if given == HERE:
        return None
    if named := given or os.environ.get("HOSTBOX_HOST"):
        return named
    if any(os.environ.get(each, "").strip() for each in EXPLICIT):
        return None
    return default()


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


def on_this_machine(saved: dict) -> bool:
    """A host saved at loopback with no channel is this machine's hostboxd. An
    ssh:// host or the Mac's Lima VM is another machine behind a tunnel. A host
    saved for one machine keeps its token, and so does one whose file does not
    say it was saved for the whole host."""
    return saved.get("scope") == "host" and loopback(saved)


def loopback(saved: dict) -> bool:
    split = urlsplit(saved["address"])
    names = split.scheme == "http" and split.hostname in LOOPBACK_NAMES
    return names and "lima" not in saved


def owner_here() -> str | None:
    try:
        return stored_token()
    except HostboxError:
        return None


AGAIN = "run hostbox connect local again"


@contextmanager
def reach(name: str | None, typed: str = "", agent: bool = False) -> Iterator[Client]:
    """On this machine's own hostboxd a caller who reads the owner token uses
    it, as with no saved host, except hostbox mcp, which is an agent's door."""
    if name is None:
        yield Client.from_env()
        return
    saved, given = load(name), os.environ.get("HOSTBOX_TOKEN", "").strip()
    token = given if given.startswith("hba_") else saved["token"]
    mine = not given and not agent and on_this_machine(saved)
    owner = owner_here() if mine else None
    with client_at(saved["address"], owner or token) as client:
        try:
            yield client
        except HostboxError as error:
            if given or agent or error.code != "permission_denied" or not typed:
                raise
            if mine and not owner:
                said = f"{error.message}; only the owner token may: run {typed}"
            elif loopback(saved) and not {"scope", "machine"} & saved.keys():
                # Its file does not say what it was saved for, so it keeps its token.
                said = f"{error.message}; to be the owner here, {AGAIN}"
            else:
                raise
            raise HostboxError(made_here(error.code, said, False), 403) from None
