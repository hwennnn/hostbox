"""Where this computer keeps the owner credential that hostbox connect --owner
pairs: apart from ~/.hostbox, which hostbox mcp reads and an agent may write.
The item holds the value with the address and install id it was made through,
and the host's file records only the place, as KIND:HANDLE."""

import base64
import json
import os
import re
import shutil
from pathlib import Path
from typing import NamedTuple

from hostbox.client.client import HostboxError, made_here
from hostbox.client.tunnel import ran

HANDLE = re.compile(r"owner-[0-9a-f]{10}")
VALUE = re.compile(r"hba_[A-Za-z0-9_-]{43}")
# The tool, and its verbs to read and to forget an item.
TOOLS = {
    "keychain": ("security", "find-generic-password", "delete-generic-password"),
    "secret-service": ("secret-tool", "lookup", "clear"),
}


class Kept(NamedTuple):
    token: str
    address: str
    install_id: str

    def sealed(self) -> str:
        made = json.dumps({"address": self.address, "installId": self.install_id})
        return f"{self.token}.{base64.urlsafe_b64encode(made.encode()).decode()}"


def opened(text: str) -> Kept | None:
    token, _, rest = text.strip().partition(".")
    try:
        made = json.loads(base64.urlsafe_b64decode(rest))
        kept = Kept(token, made["address"], made["installId"])
    except (ValueError, TypeError, KeyError):
        return None
    fits = VALUE.fullmatch(token) and isinstance(kept.address, str)
    return kept if fits and isinstance(kept.install_id, str) else None


def elsewhere(kept: Kept, saved: dict, own: bool) -> str | None:
    """Why a host's file may not send this credential: it goes only to the
    address kept with it, and only for the install that made it."""
    if kept.install_id != saved.get("install_id"):
        return f"was made through {kept.address} by another install"
    if own and kept.address != saved.get("address"):
        return f"was made through {kept.address}, not {saved.get('address')}"
    return None


def item(kind: str, handle: str) -> list[str]:
    if kind == "keychain":
        return ["-s", "hostbox", "-a", handle]
    return ["service", "hostbox", "account", handle]


def keep(handle: str, kept: Kept) -> tuple[str, str | None]:
    """The place, and what to tell the owner when it is only a file."""
    value, none = kept.sealed(), "no keychain here"
    # With no default keychain, as under a HOME of its own, a write waits out
    # its timeout before it fails.
    if shutil.which("security") and ran(["security", "default-keychain"])[0]:
        none = "no default keychain here"
    elif shutil.which("security"):
        # security -i reads the command on stdin, so the value is on no command line.
        words = " ".join(item("keychain", handle))
        ran(["security", "-i"], f"add-generic-password {words} -w {value} -U\n")
        if read(place := f"keychain:{handle}") == kept:
            return place, None
    if shutil.which("secret-tool"):
        label = f"--label=hostbox owner credential {handle}"
        ran(["secret-tool", "store", label, *item("", handle)], value)
        if read(place := f"secret-service:{handle}") == kept:
            return place, None
    path = written(folder() / handle, value)
    return f"file:{handle}", (
        f"{none}: the owner credential is in {path}, mode 0600. Anything "
        "that runs as this user and reads it is the host's owner until it expires "
        "or hostbox token revoke ends it"
    )


def folder() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or "~/.local/state").expanduser()
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    return state / "hostbox-owner"


def written(path: Path, value: str) -> Path:
    """A new file, mode 0600, in folders this makes 0700 each."""
    try:
        for each in reversed([path.parent, *path.parent.parents]):
            if not each.is_dir():
                each.mkdir(mode=0o700)
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        made = os.open(path, flags, 0o600)
    except OSError as why:
        said = f"cannot keep the owner credential in {path}: {why.strerror}"
        raise HostboxError(made_here("permission_denied", said, False), 403) from why
    with os.fdopen(made, "w") as file:
        file.write(value)
    return path


def read(place: str) -> Kept | None:
    kind, _, handle = place.partition(":")
    out, named = "", HANDLE.fullmatch(handle)
    if named and kind in TOOLS:
        tool, verb, _ = TOOLS[kind]
        shown = ["-w"] if kind == "keychain" else []
        out = ran([tool, verb, *item(kind, handle), *shown])[1]
    elif named and kind == "file" and (path := folder() / handle).is_file():
        out = path.read_text()
    return opened(out)


def forget(place: str) -> None:
    kind, _, handle = place.partition(":")
    if HANDLE.fullmatch(handle) and kind in TOOLS:
        tool, _, verb = TOOLS[kind]
        ran([tool, verb, *item(kind, handle)])
    elif HANDLE.fullmatch(handle) and kind == "file":
        (folder() / handle).unlink(missing_ok=True)
