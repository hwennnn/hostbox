"""Writes the entry that runs hostbox mcp into the MCP clients here, and takes it
out. It names a saved host and holds no token. How each client keeps a server:
claude-code, its CLI: https://code.claude.com/docs/en/mcp
codex, its CLI: https://developers.openai.com/codex/mcp
cursor: https://cursor.com/docs/context/mcp
vscode, Copilot Global: https://code.visualstudio.com/docs/agent-customization/mcp-servers
  and https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-config-dir-reference
claude-desktop: https://modelcontextprotocol.io/docs/develop/connect-local-servers
"""

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from argparse import ArgumentTypeError
from dataclasses import dataclass, field
from pathlib import Path

from hostbox.cli.commands import show
from hostbox.client.client import HostboxError, made_here
from hostbox.client.hosts import client_at, default, load, saved

TARGET = "ssh://USER@ADDR"
APPS = "Library/Application Support" if sys.platform == "darwin" else ".config"


@dataclass
class Kind:
    where: object
    key: str = "mcpServers"
    cli: str | None = None
    more: dict = field(default_factory=dict)
    seen: object = None

    def file(self, home: Path | None = None) -> Path:
        return self.where(home or Path.home())

    def installed(self) -> bool:
        if self.cli:
            return bool(shutil.which(self.cli))
        return (self.seen(Path.home()) if self.seen else self.file().parent).is_dir()


CLIENTS = {
    "claude-code": Kind(lambda h: h / ".claude.json", cli="claude"),
    "codex": Kind(
        lambda h: Path(os.environ.get("CODEX_HOME") or h / ".codex") / "config.toml",
        "mcp_servers", "codex",
    ),  # fmt: skip
    "cursor": Kind(lambda h: h / ".cursor/mcp.json"),
    "vscode": Kind(
        lambda h: Path(os.environ.get("COPILOT_HOME") or h / ".copilot")
        / "mcp-config.json",
        more={"tools": ["*"]}, seen=lambda h: h / APPS / "Code/User",
    ),  # fmt: skip
    "claude-desktop": Kind(lambda h: h / APPS / "Claude/claude_desktop_config.json"),
}


SAME = [("type", "stdio"), ("type", "local"), ("tools", ["*"])]
LEFT = {
    "already": "{0} is already there",
    "missing": "no {0} to remove",
    "other": "its {0} is not hostbox mcp --host {1}, so it stays",
}


def named(text: str) -> list[str]:
    names = [x for x in text.split(",") if x]
    if text and all(x in CLIENTS for x in names):
        return names
    raise ArgumentTypeError(f"name clients from {', '.join(CLIENTS)}")


def refused(said: str) -> HostboxError:
    return HostboxError(made_here("bad_request", said, False), 400)


def raw(path: Path) -> str | None:
    try:
        return path.read_text()
    except FileNotFoundError:
        return None


def read(kind: Kind, text: str | None = None, held: bool = False) -> dict:
    path, toml = kind.file(), kind.file().suffix == ".toml"
    text = text if held else raw(path)
    try:
        found = tomllib.loads(text or "") if toml else json.loads(text or "{}")
        if isinstance(found, dict) and isinstance(found.get(kind.key, {}), dict):
            return found
    except ValueError:
        pass
    how = "fix it first" if toml else "remove comments and trailing commas, or add"
    how += "" if toml else f" the server by hand under {kind.key}"
    plain = "TOML" if toml else "JSON"
    raise refused(f"{path} is not plain {plain}, so it stays as it is; {how}")


def ran(*words: str) -> None:
    done = subprocess.run(words, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        why = (done.stderr or done.stdout).strip() or f"it exited {done.returncode}"
        said = f"{' '.join(words[:3])} failed: {why}"
        raise HostboxError(made_here("internal", said, False))


def staged(path: Path, text: str, mode: int) -> Path:
    """A file beside path that holds text, with mode before a byte is in it."""
    fd, made = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    os.fchmod(fd, mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    return Path(made)


def edited(kind: Kind, name: str, entry: dict, judge) -> tuple[str, Path | None]:
    """Replaces the file whole, through a symlink to its target, unless another
    writer changed it since it was read; each read is judged afresh. The .bak
    holds what the last read found, put in place just before the new file."""
    path = Path(os.path.realpath(kind.file()))
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    bak = path.with_name(path.name + ".bak")
    for _ in range(3):
        old = raw(path)
        servers = (found := read(kind, old, held=True)).setdefault(kind.key, {})
        if (verb := judge(servers.get(name))) == "conflict":
            said = f"{kind.file()} has another server named {name} now; "
            raise refused(said + "--replace replaces it, and it stays as it is")
        if verb in LEFT:
            return verb, None
        servers.pop(name, None)
        servers.update({} if verb == "remove" else {name: kind.more | entry})
        mode = stat.S_IMODE(path.stat().st_mode) if old is not None else 0o600
        fresh = staged(path, json.dumps(found, indent=2) + "\n", mode)
        before = staged(path, old, mode) if old is not None else None
        if raw(path) == old:
            if before:
                before.replace(bak)
            fresh.replace(path)
            return verb, bak if before else None
        for each in (fresh, before):
            if each:
                each.unlink()
    said = f"{kind.file()} kept changing while hostbox wrote it, so it stays; try again"
    raise refused(said)


def runs(entry: dict) -> tuple:
    """What a server runs: any field but its command and args changes that."""
    rest = {k: v for k, v in entry.items() if v not in (None, "", [], {})}
    rest = {k: v for k, v in rest.items() if (k, v) not in SAME}
    return rest.pop("command", None), rest.pop("args", None), rest


def ours(now, entry: dict) -> bool:
    """A server that runs a hostbox's mcp --host for the entry's host."""
    command, words, _ = runs(now if isinstance(now, dict) else {})
    hostbox = isinstance(command, str) and Path(command).name == "hostbox"
    return hostbox and isinstance(words, list) and words[:3] == entry["args"][:3]


def host_of(now) -> str | None:
    """The host a server runs hostbox mcp for, if it is a hostbox's."""
    words = runs(now if isinstance(now, dict) else {})[1]
    words = words if isinstance(words, list) and len(words) > 2 else []
    named = words[:2] == ["mcp", "--host"] and isinstance(words[2], str)
    return words[2] if named and ours(now, {"args": words}) else None


def judged(now, entry: dict, adding: bool, replace: bool) -> str:
    """What to do with a client's server of that name, as it is now."""
    now = {} if now is not None and not isinstance(now, dict) else now
    if adding and runs(now or {}) == (entry["command"], entry["args"], {}):
        return "already"
    if adding:
        return "add" if now is None else "replace" if replace else "conflict"
    return "missing" if now is None else "remove" if ours(now, entry) else "other"


def commands(kind: Kind, name: str, entry: dict, verb: str) -> list[list[str]]:
    claude, user, said = kind.cli == "claude", [name], []
    user = ["--scope", "user", name] if claude else user
    if verb != "add":
        said.append([kind.cli, "mcp", "remove", *user])
    if verb != "remove":
        more = [json.dumps(entry)] if claude else ["--", entry["command"]]
        more += [] if claude else entry["args"]
        said.append([kind.cli, "mcp", "add-json" if claude else "add", *user, *more])
    return said


def put(kind: Kind, name: str, entry: dict, verb: str, judge) -> tuple:
    """Adds, replaces, or removes the server, through the client's own CLI where
    it has one, which then answers for a write meanwhile."""
    if not kind.cli:
        return edited(kind, name, entry, judge)
    for words in commands(kind, name, entry, verb):
        ran(*words)
    return verb, None


def planned(kind: Kind, name: str, entry: dict, verb: str) -> str:
    """Exactly the command a change runs, or the entry the file would hold."""
    if kind.cli:
        said = (shlex.join(x) for x in commands(kind, name, entry, verb))
        return f"would run {', then '.join(said)}, which changes {kind.file()}"
    got = "" if verb == "remove" else f": {json.dumps(kind.more | entry)}"
    return f"would {verb} {name} at {kind.file()}{got}"


def asked() -> list[str]:
    if not sys.stdin.isatty():
        raise refused(f"name the clients: --add-to {','.join(CLIENTS)}")
    found = [x for x, kind in CLIENTS.items() if kind.installed()]
    return [x for x in found if input(f"Add hostbox to {x}? [y/N] ") in ("y", "Y")]


def slots(host: str) -> list[str]:
    """The names a host's server goes under, the first for one it adds."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "-", host)
    return ["hostbox", f"hostbox-{safe}"][:: 1 if host == default() else -1]


def program() -> str:
    """How an MCP client starts this hostbox: by name where PATH finds it, else by the
    path it was started by, as from a checkout's .venv."""
    started = Path(sys.argv[0]).absolute()
    here = started.name == "hostbox" and os.access(started, os.X_OK)
    return str(started) if here and not shutil.which("hostbox") else "hostbox"


def change(args, quiet: bool) -> None:
    """Each client is read first, and nothing changes while one refuses."""
    host = args.name or default()
    if host is None:
        raise refused("no default host: give --name, or run hostbox connect first")
    pinned = load(host).get("machine") if args.add_to is not None else None
    entry = {"command": shutil.which("hostbox") or program()}
    entry["args"] = ["mcp", "--host", host] + (["--machine", pinned] if pinned else [])
    names = slots(host)
    adding = args.add_to is not None

    def judge(now) -> str:
        return judged(now, entry, adding, args.replace)

    plan, lines = [], []
    for each in (args.add_to or asked()) if adding else args.remove_from:
        kind = CLIENTS[each]
        if not kind.installed():
            lines.append(f"{each}: not installed")
            continue
        found = read(kind).get(kind.key, {})
        held = [x for x in names if ours(found.get(x), entry)]
        held.sort(key=lambda x: judge(found.get(x)) != "already")
        for name in (held if not adding else held[:1]) or names[:1]:
            verb = judge(found.get(name))
            if verb == "conflict":
                said = f"{each} has another server named {name}, at {kind.file()}"
                if theirs := host_of(found.get(name)):
                    said += f", which runs hostbox mcp --host {theirs}"
                said += "; "
                raise refused(said + "--replace replaces it, and nothing was changed")
            if verb in LEFT:
                lines.append(f"{each}: {LEFT[verb].format(name, host)}")
            else:
                plan.append((each, kind, name, verb))
    for each, kind, name, verb in plan:
        if args.dry_run:
            lines.append(f"{each}: {planned(kind, name, entry, verb)}")
            continue
        verb, bak = put(kind, name, entry, verb, judge)
        if verb in LEFT:
            lines.append(f"{each}: {LEFT[verb].format(name, host)}")
            continue
        verb = f"{verb.rstrip('e')}ed"
        kept = f"; the file before is {bak}" if bak else ""
        lines.append(f"{each}: {verb} {name} at {kind.file()}{kept}")
    text, said = "\n".join(lines), {"name": names[0], "entry": entry, "clients": lines}
    print(text, file=sys.stderr) if quiet else show(args, said, text)


def answer(host: str) -> str:
    """Nothing when the host takes its own saved token, never HOSTBOX_TOKEN."""
    try:
        saved = load(host)
        if not saved["token"].strip():
            return f"{host} has no saved token, so nothing was sent"
        pinned = saved.get("machine")
        with client_at(saved["address"], saved["token"]) as client:
            path = f"/v1/machines/{pinned}" if pinned else "/v1/host"
            client.request("GET", path, budget=0, timeout=15)
    except (HostboxError, OSError) as error:
        return getattr(error, "message", None) or str(error)
    return ""


def by_hand(kind: Kind, name: str) -> str:
    """How to take out a server that connect, which writes only its own names,
    cannot."""
    if kind.cli:
        return shlex.join(commands(kind, name, {}, "remove")[0])
    return f"remove {name} from {kind.file()} by hand, as hostbox did not write it"


def added(each: str, kind: Kind, found: dict) -> str:
    if (host := default()) is None and (hosts := saved()):
        some = f"--name HOST, with HOST one of {', '.join(hosts)}"
        return f"hostbox connect --add-to {each} {some}"
    if host is None:
        return f"hostbox connect {TARGET} --add-to {each}"
    if (slot := slots(host)[0]) in found:
        said = f"{kind.file()} has another server named {slot}, which hostbox did not"
        return f"{said} write: rename it by hand, then hostbox connect --add-to {each}"
    return f"hostbox connect --add-to {each}"


def looked() -> list[dict]:
    """Reads each client's file, runs no client's CLI, and asks each host once."""
    asked, rows, hosts = {}, [], saved()
    for each, kind in CLIENTS.items():
        fix = None
        try:
            found = read(kind).get(kind.key, {}) if kind.installed() else None
        except HostboxError as error:
            found, said = {}, error.message
        except (OSError, ValueError) as error:  # ValueError: not UTF-8
            why = getattr(error, "strerror", None) or "it is not UTF-8"
            found, said = {}, f"cannot read {kind.file()}: {why}"
        else:
            said = "not installed" if found is None else "no hostbox server"
            fix = None if found is None else added(each, kind, found)
        held = {x: host_of(e) for x, e in (found or {}).items() if host_of(e)}
        for name, host in held.items():
            told, command = f"{name} runs hostbox mcp --host {host}", found[name]
            command, fix, why = command["command"], None, ""
            mine = name in slots(host)
            gone = f"hostbox connect --remove-from {each} --name {host}"
            gone = gone if mine else by_hand(kind, name)
            twin = any(x != name and h == host for x, h in held.items())
            if host not in hosts:  # first: no fix of the command works without it
                why = f"{host} is not a saved host"
                fix = f"hostbox connect {TARGET} --name {host} saves it again, "
                fix += f"or {gone}"
            elif not shutil.which(command):
                where = "there" if os.path.isabs(command) else "on PATH"
                why = f"its command {command} is not {where}"
                fix = f"hostbox connect --add-to {each} --name {host}"
                fix = f"{fix} --replace" if mine else f"{gone}, then {fix}"
                if twin:  # another server already runs this host: this one goes
                    away = shlex.join(commands(kind, name, {}, "remove")[0]) if (
                        kind.cli) else f"remove it from {kind.file()} by hand"
                    fix = f"another server already runs {host}, so {name} goes: {away}"
            if not why and host not in asked:
                asked[host] = answer(host)
            if why:
                told += f", but {why}"
            elif why := asked[host]:
                told += f", which does not answer: {why}"
                fix = f"hostbox status --host {host}"
            else:
                told += ", which answers"
            rows.append({"client": each, "server": name, "host": host,
                         "error": why or None, "said": told, "fix": fix})  # fmt: skip
        if not held:
            rows.append({"client": each, "server": None, "host": None,
                         "error": said, "said": said, "fix": fix})  # fmt: skip
    return rows


def text(rows: list[dict]) -> str:
    said = (f"{x['client']}: {x['said']}" for x in rows)
    fixes = (f"\n  next: {x['fix']}" if x["fix"] else "" for x in rows)
    return "\n".join(a + b for a, b in zip(said, fixes, strict=True))


def check(args) -> int:
    rows = looked()
    show(args, {"clients": rows}, text(rows))
    ours = [x for x in rows if x["host"]]
    return 0 if ours and not any(x["error"] for x in ours) else 1
