import json
import os
import secrets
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
from hostbox.dirs import dirs

NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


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


def create(client: Client, args) -> None:
    days = None if args.expires == "never" else int(args.expires.removesuffix("d"))
    body = given(
        name=args.name, scope="machine" if args.machine is not None else args.scope,
        machineId=args.machine, maxMachines=args.max_machines,
    ) | {"expiresInDays": days}  # fmt: skip
    host = args.host or os.environ.get("HOSTBOX_HOST") or None
    reach = None if args.json else address(client.url, host)
    made = client.create_token(body)
    said = "" if args.json else lines(client.url, made["token"], host, reach)
    show(args, made, headline(made) + said)


def ls(client: Client, args) -> None:
    tokens = client.tokens()
    rows = [("NAME", "SCOPE", "MACHINES", "LAST USED", "EXPIRES", "ID")]
    rows += [
        (x["name"], x["scope"], str(x["machines"]), day(x["lastUsedAt"], "never"),
         "revoked" if x["revokedAt"] else day(x["expiresAt"], "never"), x["id"])
        for x in tokens
    ]  # fmt: skip
    text = table(rows) if tokens else "No tokens. Run hostbox token create to make one."
    show(args, {"tokens": tokens}, text)


def revoke(client: Client, args) -> None:
    x = client.revoke_token(args.name, args.stop)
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
