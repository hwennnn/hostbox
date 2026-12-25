import json
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

from hostbox import durable
from hostbox.cli.commands import show
from hostbox.cli.terminal import inert
from hostbox.dirs import dirs
from hostbox.host.box import temporary
from hostbox.host.probe import PORT

TAILSCALE_SECONDS = 30
NAMES = re.compile(r"(?m)^(allowed_hosts\s*=\s*\[[^\]\n]*?),?\s*\]")
SERVER = re.compile(r"(?m)^\[server\][ \t]*\r?$")


class CannotExpose(Exception):
    pass


def tailscale(*argv: str) -> str:
    try:
        done = subprocess.run(
            ["tailscale", *argv], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=TAILSCALE_SECONDS,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as cause:
        raise CannotExpose(f"tailscale {argv[0]} did not finish: {cause}") from cause
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()
        raise CannotExpose(f"tailscale {argv[0]} failed: {said}")
    return done.stdout


def tailnet_name(status: str) -> str:
    try:
        found = json.loads(status)
        running = found["BackendState"] == "Running"
        name = found["Self"]["DNSName"].rstrip(".").lower()
    except (KeyError, TypeError, AttributeError) as cause:
        raise CannotExpose("tailscale status said something unexpected") from cause
    if not running:
        raise CannotExpose("tailscale is not running here; try tailscale up")
    if name:
        return name
    raise CannotExpose("this device has no tailnet name; turn on MagicDNS")


def known_names(config: dict) -> list[str]:
    server = config.get("server", {})
    names = server.get("allowed_hosts", []) if isinstance(server, dict) else None
    if isinstance(names, list) and all(isinstance(name, str) for name in names):
        return names
    raise CannotExpose("[server] allowed_hosts must be a list of names")


def allowing(text: str, name: str) -> str:
    config = tomllib.loads(text)
    names, quoted = known_names(config), json.dumps(name)
    if name in names:
        return text
    if "allowed_hosts" in config.get("server", {}):
        comma = ", " if names else ""
        edited = NAMES.sub(lambda found: f"{found[1]}{comma}{quoted}]", text, count=1)
    elif "server" in config:
        line = f"[server]\nallowed_hosts = [{quoted}]"
        edited = SERVER.sub(lambda _: line, text, count=1)
    else:
        edited = f"{text}\n[server]\nallowed_hosts = [{quoted}]\n"
    try:
        if known_names(tomllib.loads(edited)) == [*names, name]:
            return edited
    except tomllib.TOMLDecodeError:
        pass
    raise CannotExpose(f"add {name} to [server] allowed_hosts by hand, then run again")


def prepared(path: Path, edited: str) -> Path:
    """On disk before its name, under the temporary name the installer knows."""
    path.parent.mkdir(mode=0o700, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    fresh = temporary(path)
    if fresh.is_file() and not fresh.is_symlink():
        fresh.unlink()
    made = os.open(fresh, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(made, "wb") as file:
        os.fchmod(file.fileno(), mode)
        file.write(edited.encode())
        file.flush()
        os.fsync(file.fileno())
    return fresh


def expose(path: Path) -> dict:
    name = tailnet_name(tailscale("status", "--json"))
    text = path.read_bytes().decode() if path.exists() else ""
    edited = allowing(text, name)
    fresh = prepared(path, edited)
    try:
        tailscale("serve", "--bg", str(PORT))
        fresh.replace(path)
        durable.sync(path.parent)
    finally:
        fresh.unlink(missing_ok=True)
    return {"url": f"https://{name}", "restartNeeded": edited != text}


def run(_: None, args) -> int:
    try:
        done = expose(dirs().config / "config.toml")
    except (CannotExpose, ValueError, OSError) as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    lines = [f"{done['url']} now reaches hostboxd, inside your tailnet only."]
    if done["restartNeeded"]:
        lines.append("Restart hostboxd so it answers to that name.")
    lines.append(f"On the agent's computer: hostbox connect {done['url']}")
    show(args, done, "\n".join(lines))
    return 0
