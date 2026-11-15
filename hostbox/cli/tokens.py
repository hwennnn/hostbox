import json
import os
import re
import secrets
import shlex
import stat
import tomllib
from urllib.parse import urlsplit

from hostbox.cli.commands import given, show, table
from hostbox.client.client import (
    DEFAULT_URL,
    LOOPBACK_NAMES,
    Client,
    HostboxError,
    made_here,
)
from hostbox.client.hosts import HERE, chosen, load
from hostbox.client.tunnel import in_lima, on_host, parse_ssh
from hostbox.dirs import dirs

NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
STATUS = {2: 400, 3: 403, 4: 404, 5: 429}


def day(stamp: str | None, otherwise: str) -> str:
    return stamp[:10] if stamp else otherwise


def headline(x: dict) -> str:
    parts = [f"Token {x['name']}", f"scope {x['scope']}"]
    if x["scope"] == "own":
        parts.append(f"{x['maxMachines']} machines")
    if x["machineId"]:
        parts.append(f"machine {x['machineId']}")
    parts.append(f"expires {x['expiresAt'][:10]}" if x["expiresAt"] else "no expiry")
    return f"{', '.join(parts)}.\nIt is shown once.\n\n"


def tailnet_name() -> str | None:
    path = dirs().config / "config.toml"
    try:
        server = tomllib.loads(path.read_text()).get("server", {})
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as why:
        said = f"cannot read [server] allowed_hosts in {path} ({why})"
        raise HostboxError(made_here("permission_denied", said, False), 403) from why
    names = server.get("allowed_hosts") if isinstance(server, dict) else None
    first = names[0] if isinstance(names, list) and names else None
    return first.lower() if isinstance(first, str) else None


def the_usual_port(url: str) -> bool:
    """tailscale serve and a bare HOSTBOX_TOKEN both reach the loopback port
    8817, and only that one."""
    split, usual = urlsplit(url), urlsplit(DEFAULT_URL)
    return (split.scheme, split.port) == (usual.scheme, usual.port) and (
        split.hostname in LOOPBACK_NAMES
    )


def address(url: str, host: str | None) -> str | None:
    if url.startswith("https://"):
        return url.rstrip("/")
    if host or not the_usual_port(url):
        return None
    return f"https://{name}" if (name := tailnet_name()) else None


def paste(url: str, value: str, host: str | None) -> str:
    return lines(url, value, host, address(url, host))


def lines(url: str, value: str, host: str | None, reach: str | None) -> str:
    if reach:
        mcp = f"{reach}/mcp"
        return (
            f"  address  {mcp}\n  token    {value}\n\nClaude Code:\n"
            f"  claude mcp add --transport http hostbox {mcp} \\\n"
            f'    --header "Authorization: Bearer {value}"'
        )
    argv = ["mcp", "--host", host] if host else ["mcp"]
    env = {"HOSTBOX_TOKEN": value}
    if not host and not the_usual_port(url):
        env = {"HOSTBOX_URL": url} | env
    entry = {"command": "hostbox", "args": argv, "env": env}
    return json.dumps(entry)


def answered(status: int | None, out: str) -> dict | None:
    """What hostbox --json printed on the host, after anything a login
    script printed first."""
    start = re.search(r"^\{$", out, re.MULTILINE)
    try:
        answer = json.loads(out[start.start() :]) if start else None
        if isinstance(answer, dict) and "error" in answer:
            raise HostboxError(answer["error"], STATUS.get(status or 0))
    except (ValueError, KeyError, TypeError):
        return None
    return answer if status == 0 and isinstance(answer, dict) else None


def on_the_host(host: str | None, verb: str, flags=(), name=None) -> dict | None:
    """Only the owner token makes, lists, and ends tokens, and it never leaves
    the host. A host saved by ssh:// runs the command there, over SSH, as
    connect runs hostbox pair."""
    saved = load(host) if host else {}
    address = saved.get("address", "")
    words = ["sudo", "hostbox", "token", verb]
    named = ["--", name] if name is not None else []
    typed = shlex.join(words + named[1:])
    if address.startswith("https://"):
        said = f"{host} holds no owner token: run {typed} on the host"
        raise HostboxError(made_here("bad_request", said, False), 400)
    sent = (*words, f"--host={HERE}", "--json", *flags, *named)
    if lima := saved.get("lima"):
        status, out, said = in_lima(lima, *sent)
    elif address.startswith("ssh://"):
        status, out, said = on_host(parse_ssh(address), *sent)
    else:
        return None
    if (answer := answered(status, out)) is not None:
        return answer
    why = said.splitlines()[-1] if said else f"it exited {status}"
    message = f"{why}; run {typed} on the host"
    raise HostboxError(made_here("host_unavailable", message, False))


def picked(args) -> str | None:
    """The host main read once for this command."""
    return args.chosen if hasattr(args, "chosen") else chosen(args.host)


def create(client: Client, args) -> None:
    days = None if args.expires == "never" else int(args.expires.removesuffix("d"))
    body = given(
        name=args.name, scope="machine" if args.machine is not None else args.scope,
        machineId=args.machine, maxMachines=args.max_machines,
    ) | {"expiresInDays": days}  # fmt: skip
    flags = ["--expires", args.expires]
    flags += ["--machine", args.machine] if args.machine is not None else []
    flags += ["--all"] if args.scope == "all" else []
    flags += ["--max-machines", str(args.max_machines)] if args.max_machines else []
    host = picked(args)
    lima = host and "lima" in load(host)
    reach = client.url if lima else None if args.json else address(client.url, host)
    made = on_the_host(host, "create", flags, args.name) or client.create_token(body)
    said = "" if args.json else lines(client.url, made["token"], host, reach)
    show(args, made, headline(made) + said)


def ls(client: Client, args) -> None:
    there = on_the_host(picked(args), "ls")
    tokens = there["tokens"] if there else client.tokens()
    rows = [("NAME", "SCOPE", "MACHINES", "LAST USED", "EXPIRES", "ID")]
    rows += [
        (x["name"], x["scope"], str(x["machines"]), day(x["lastUsedAt"], "never"),
         "revoked" if x["revokedAt"] else day(x["expiresAt"], "never"), x["id"])
        for x in tokens
    ]  # fmt: skip
    text = table(rows) if tokens else "No tokens. Run hostbox token create to make one."
    show(args, {"tokens": tokens}, text)


def revoke(client: Client, args) -> None:
    stop = ["--stop"] if args.stop else []
    there = on_the_host(picked(args), "revoke", stop, args.name)
    x = there or client.revoke_token(args.name, args.stop)
    show(args, x, f"{x['name']} revoked")


def rotate_owner(_: None, args) -> None:
    path = dirs().config / "token"
    if args.host:
        said = "rotate-owner acts on this host: run it there, with sudo"
        raise HostboxError(made_here("bad_request", said, False), 400)
    if not path.is_file():
        said = f"{path} is missing: hostbox up or hostbox host install makes it"
        raise HostboxError(made_here("not_found", said, False), 404)
    found, fresh = path.stat(), path.with_name(".token.new")
    fresh.unlink(missing_ok=True)
    with os.fdopen(os.open(fresh, NEW_FILE, 0o600), "w") as file:
        if os.fstat(file.fileno()).st_gid != found.st_gid:
            os.fchown(file.fileno(), found.st_uid, found.st_gid)
        os.fchmod(file.fileno(), stat.S_IMODE(found.st_mode))
        file.write(f"hbo_{secrets.token_urlsafe(32)}")
    os.replace(fresh, path)
    said = f"A new owner token is in {path}. Paired clients pair again."
    show(args, {"path": str(path)}, said)
