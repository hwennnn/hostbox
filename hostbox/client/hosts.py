"""Save host profiles and select the connection for a command."""

import fcntl
import json
import os
import re
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from hostbox.client import keychain
from hostbox.client.client import (
    DEFAULT_URL,
    LOOPBACK_NAMES,
    Client,
    HostboxError,
    HostKeyRefused,
    daemon_identity,
    made_here,
    stored_token,
)
from hostbox.client.client import (
    plain_loopback as plain_loopback,
)
from hostbox.client.tunnel import (
    HERE,
    Tunnel,
    lima_key,
    lima_ssh,
    lima_status,
    parse_ssh,
)
from hostbox.dirs import dirs

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def path_of(name: str) -> Path:
    if not NAME.fullmatch(name):
        said = f"{name!r} is not a host name; use letters, digits, dots, and dashes"
        raise HostboxError(made_here("bad_request", said, False), 400)
    return Path.home() / ".hostbox/hosts" / f"{name}.toml"


def load(name: str) -> dict:
    path = path_of(name)
    try:
        found = tomllib.loads(path.read_text())
    except FileNotFoundError as cause:
        said = f"no host {name}; run hostbox connect first"
        raise HostboxError(made_here("not_found", said, False), 404) from cause
    except ValueError as cause:  # Not TOML, or not text: a power loss leaves either.
        raise torn(path, name) from cause
    if not all(isinstance(found.get(key), str) for key in ("address", "token")):
        raise torn(path, name)
    return found


def torn(path: Path, name: str) -> HostboxError:
    if name == "local":
        said = f"{path} is torn. Repair it or restore it from a trusted backup "
        said += "before running hostbox connect local"
    else:
        said = f"{path} is torn, so {name} cannot be reached; hostbox connect saves it "
        said += f"again with --name {name}, or delete the file"
    return HostboxError(made_here("not_found", said, False), 404)


def folder() -> Path:
    hosts = Path.home() / ".hostbox/hosts"
    hosts.parent.mkdir(mode=0o700, exist_ok=True)
    hosts.mkdir(mode=0o700, exist_ok=True)
    return hosts


@contextmanager
def choosing(name: str = ".lock") -> Iterator[None]:
    with (folder() / name).open("w") as lock:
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
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)
    from hostbox import durable  # ctypes: a command that saves no host needs none.

    durable.sync(path.parent)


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
    except (HostboxError, OSError):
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
    if os.environ.get("HOSTBOX_URL", "").strip():
        return None
    marked = default()
    if not os.environ.get("HOSTBOX_TOKEN", "").strip():
        return marked
    # A bare token goes to loopback port 8817, so only where the default is.
    if marked and not the_usual_port(address_of(marked) or ""):
        said = (
            f"HOSTBOX_TOKEN is set without HOSTBOX_HOST, and the default host "
            f"{marked} is not at {DEFAULT_URL}: set HOSTBOX_HOST={marked} to use "
            "the token there, or HOSTBOX_URL to name the server"
        )
        raise HostboxError(made_here("bad_request", said, False), 400)
    return None


def the_usual_port(url: str) -> bool:
    """tailscale serve and a bare HOSTBOX_TOKEN both reach the loopback port
    8817, and only that one."""
    return same_server(url, DEFAULT_URL)


def same_server(one: str, other: str) -> bool:
    def place(url: str) -> tuple:
        split = urlsplit(url)
        here = split.hostname in LOOPBACK_NAMES
        return (
            split.scheme, None if here else split.hostname, here, split.port,
            split.path or "/", split.query, split.fragment,
            split.username, split.password,
        )

    try:
        return place(one) == place(other)
    except ValueError:  # Its port is not one.
        return False


@contextmanager
def client_at(
    address: str, token: str | None = None, place: str | None = None
) -> Iterator[Client]:
    """place names the keychain item a lima:// address came from, to reseal."""
    if not address.startswith(("ssh://", "lima://")):
        yield Client(address, token)
        return
    ssh = lima_ssh(address) if address.startswith("lima://") else parse_ssh(address)
    tunnel = Tunnel(ssh, repin(place) if place and ssh.key else None)
    try:
        yield Client(DEFAULT_URL, token, transport=tunnel)
    finally:
        tunnel.close()


def repin(place: str) -> Callable[[str], str]:
    """A restart may give a Mac's virtual machine new host keys. The new pin is
    read as the first was, through limactl shell while Lima says the virtual
    machine runs, and never taken from what answered its SSH port."""

    def again(refused: str) -> str:
        kept = keychain.read(place)
        if not kept or not kept.address.startswith("lima://"):
            raise HostKeyRefused(refused)
        lima, old = lima_ssh(kept.address), kept.address.partition("#")[0]
        name = lima.destination.removeprefix("lima-")
        status, key, why = lima_status(name), "", ""
        if status == "Running":
            key, why = lima_key(name)
        if status != "Running":
            said = f"the virtual machine {name} is {status}: hostbox up starts it"
        elif not key:
            said = f"the virtual machine {name} runs, but limactl shell reads no "
            said += f"host key there: {why}"
        elif key == lima.key:
            said = f"the virtual machine {name} runs with the host key pinned here, "
            said += "so another program answers its SSH port"
        else:
            keychain.stored(place, kept._replace(address=f"{old}#{key}"))
            return key
        raise HostKeyRefused(f"{refused}; {said}")

    return again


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


def through(saved: dict) -> str:
    """A Mac's owner credential goes only through the channel kept with it,
    which proves the virtual machine, so its command goes there whole."""
    kept = keychain.read(saved["owner"])
    via = kept.address if kept else ""
    return via if via.startswith(f"lima://{saved['lima']}#") else saved["address"]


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
    identity = daemon_identity(dirs(), saved["address"]) if mine else None
    local = identity[0] if identity else None
    owner = owner_here() if local else None
    if owner and daemon_identity(dirs(), local) != identity:
        owner = None
    held = not given and not agent and "lima" in saved and "owner" in saved
    address = through(saved) if held else local or saved["address"]
    place = saved["owner"] if held and address != saved["address"] else None
    with client_at(address, owner or token, place) as client:
        client.lima, client.address = saved.get("lima"), saved["address"]
        client.sent = "owner" if owner else "env" if token == given else "saved"
        try:
            yield client
        except HostboxError as error:
            if given or agent or error.code != "permission_denied":
                raise
            if mine and not owner and typed and the_usual_port(address):
                said = f"{error.message}; only the owner token may: run {typed}"
            elif loopback(saved) and not {"scope", "machine"} & saved.keys():
                # Its file does not say what it was saved for, so it keeps its token.
                said = f"{error.message}; to be the owner here, {AGAIN}"
            else:
                raise
            raise HostboxError(made_here(error.code, said, False), 403) from None
