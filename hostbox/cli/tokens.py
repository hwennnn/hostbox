import json
import os
import re
import secrets
import shlex
import stat
import sys
import tomllib
from datetime import UTC, datetime

from hostbox import durable
from hostbox.cli import acting
from hostbox.cli.commands import given, show, table
from hostbox.client import keychain
from hostbox.client.client import (
    Client,
    HostboxError,
    made_here,
)
from hostbox.client.hosts import HERE, choosing, chosen, load, save, the_usual_port
from hostbox.client.tunnel import in_lima, on_host, parse_ssh
from hostbox.dirs import dirs

NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
STATUS = {2: 400, 3: 403, 4: 404, 5: 429}


def day(stamp: str | None, otherwise: str) -> str:
    return stamp[:10] if stamp else otherwise


def headline(x: dict) -> str:
    parts = [f"Token {x['name']}", f"scope {x['scope']}"]
    if x["scope"] == "own":
        most = x["maxMachines"]
        parts.append(f"{most} machine{'s' * (most > 1)} at most")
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


def as_owner(host: str, client: Client | None) -> bool:
    """Whether the owner credential of a host saved with --owner is live, and
    now sent in place of the agent token. Without it, these verbs go over SSH
    and sudo, and say why."""
    if client and client.sent == "owner":
        return True
    if not client or not (saved := acting.owned(host, client)):
        return False
    if client.address != saved["address"]:
        return False
    why = acting.credential(host, saved, client, renews=False)
    return instead(*why) if why else True


def instead(why: str, then: str) -> bool:
    print(f"{why}, so this goes over SSH and sudo; {then}", file=sys.stderr)
    return False


def on_the_host(
    host: str | None, verb: str, flags=(), name=None, group="token", given=None,
    client=None, owner=True,
) -> dict | None:  # fmt: skip
    """Only the owner token makes, lists, and ends tokens, and sets secrets,
    and it never leaves the host. A host saved by ssh:// runs the command
    there, over SSH, as connect runs hostbox pair, unless it was saved with an
    owner credential."""
    saved = load(host) if host else {}
    address = saved.get("address", "")
    if host and owner and as_owner(host, client):
        return None
    words = ["sudo", "hostbox", group, verb]
    named = ["--", name] if name is not None else []
    typed = shlex.join(words + named[1:])
    if address.startswith("https://") and group == "token":
        said = f"{host} holds no owner token: run {typed} on the host"
        raise HostboxError(made_here("bad_request", said, False), 400)
    here = f"--on={HERE}" if verb == "set" else f"--host={HERE}"
    sent = (*words, here, "--json", *flags, *named)
    if lima := saved.get("lima"):
        status, out, said = in_lima(lima, *sent, given=given)
    elif address.startswith("ssh://"):
        status, out, said = on_host(parse_ssh(address), *sent, given=given)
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
    if args.scope == "owner" and not args.json:
        said = "--owner is for hostbox connect --owner, which keeps the token in the "
        said += "keychain; with --json it is printed once"
        raise HostboxError(made_here("bad_request", said, False), 400)
    days = None if args.expires == "never" else int(args.expires.removesuffix("d"))
    body = given(
        name=args.name, scope="machine" if args.machine is not None else args.scope,
        machineId=args.machine, maxMachines=args.max_machines,
    ) | {"expiresInDays": days}  # fmt: skip
    flags = ["--expires", args.expires]
    flags += ["--machine", args.machine] if args.machine is not None else []
    flags += [f"--{args.scope}"] if args.scope in ("all", "owner") else []
    flags += ["--max-machines", str(args.max_machines)] if args.max_machines else []
    host = picked(args)
    lima = host and "lima" in load(host)
    reach = client.url if lima else None if args.json else address(client.url, host)
    # An owner credential makes no other one, so --owner goes over SSH and sudo.
    mine = args.scope != "owner"
    there = on_the_host(host, "create", flags, args.name, client=client, owner=mine)
    made = there or client.create_token(body)
    said = "" if args.json else lines(client.url, made["token"], host, reach)
    show(args, made, headline(made) + said)


def live(x: dict, now: datetime) -> bool:
    ends = x["expiresAt"]
    return not x["revokedAt"] and (not ends or datetime.fromisoformat(ends) > now)


def found_made(client: Client, host: str | None, ref: str) -> tuple[dict, bool]:
    """What ref made, as the host finds it over every token it ever had: the id
    is the key, and a name only while one token ever had it. True over SSH."""
    there = on_the_host(host, "ls", ["--made-by", ref], client=client)
    found = there or client.made_by(ref)
    if "maker" not in found:
        said = "this host does not record which owner credential made a token: "
        said += "hostbox host upgrade on it brings a release that does"
        raise HostboxError(made_here("bad_request", said, False), 400)
    return found, there is not None


def who(x: dict) -> str:
    return f"{x['name']} ({x['id']})"


def still_made(found: dict, then: str) -> str:
    """No cascade: what an owner credential made stays until it is ended on purpose."""
    if "maker" not in found:
        return "The host does not record which tokens it made."
    n = sum(live(x, datetime.now(UTC)) for x in found["tokens"])
    ends = then.format(f"token revoke --made-by {found['maker']['id']}")
    many = f"It made {n} live token{'s' * (n != 1)}, which stay live"
    return f"{many}: {ends} ends them." if n else "It made no live token."


def rows(tokens: list[dict], named: list[dict]) -> str:
    names = {x["id"]: who(x) for x in named}
    head = [("NAME", "SCOPE", "MACHINES", "LAST USED", "EXPIRES", "MADE BY", "ID")]
    return table(head + [
        (x["name"], x["scope"], str(x["machines"]), day(x["lastUsedAt"], "never"),
         "revoked" if x["revokedAt"] else day(x["expiresAt"], "never"),
         names.get(by, by) if (by := x.get("madeBy")) else "-", x["id"])
        for x in tokens
    ])  # fmt: skip


NONE = "No tokens. Run hostbox token create to make one."


def ls(client: Client, args) -> None:
    if args.made_by is not None:
        found, _ = found_made(client, picked(args), args.made_by)
        made, by = found["tokens"], who(found["maker"])
        text = rows(made, [found["maker"]]) if made else f"{by} made no token"
        return show(args, found, text)
    there = on_the_host(picked(args), "ls", client=client)
    tokens = there["tokens"] if there else client.tokens()
    show(args, {"tokens": tokens}, rows(tokens, tokens) if tokens else NONE)


def revoke(client: Client, args) -> None:
    if (args.name is None) == (args.made_by is None):
        args.parser.error("revoke takes NAME or --made-by NAME")
    stop, host = ["--stop"] if args.stop else [], picked(args)
    if args.made_by is not None:
        return revoke_made(client, args, host, stop)
    there = on_the_host(host, "revoke", stop, args.name, client=client)
    tokens = None if there else client.tokens()
    try:
        x = there or client.revoke_token(args.name, args.stop)
    except HostboxError as error:
        # Only another owner credential refuses this one; the owner token may.
        mine = host and load(host).get("owner")
        target = [y for y in tokens or [] if args.name in (y["id"], y["name"])]
        itself = mine and target and mine.partition(":")[2] == target[-1]["name"]
        if itself and error.code == "invalid_key":
            said = f"{args.name} revoked{GONE}{made(tokens, target[-1])}"
            return show(args, forgot(host, mine), said)
        if not mine or error.code != "permission_denied":
            raise
        print(f"{error.message}, so this goes over SSH and sudo", file=sys.stderr)
        x = on_the_host(host, "revoke", stop, args.name, owner=False)
    gone = GONE if ended_here(host, x) else ""
    show(args, x, f"{x['name']} revoked{gone}{made(tokens, x)}")


def made(tokens: list[dict] | None, x: dict) -> str:
    if x["scope"] != "owner":
        return ""
    if tokens is None:
        return f"\nhostbox token ls --made-by {x['id']} lists the tokens it made."
    if any("madeBy" not in y for y in tokens):
        return "\n" + still_made({}, "")
    found = {"tokens": [y for y in tokens if y["madeBy"] == x["id"]], "maker": x}
    return "\n" + still_made(found, "hostbox {}")


def revoke_made(client: Client, args, host: str | None, stop: list[str]) -> int | None:
    found, there = found_made(client, host, args.made_by)
    by, now = found["maker"], datetime.now(UTC)
    ends = [x for x in found["tokens"] if live(x, now)]
    if not ends:
        return show(args, {"tokens": []}, f"{who(by)} made no live token")
    said = f"{who(by)} made these live tokens:\n{rows(ends, [by])}"
    if any(x["name"].startswith("paired-") for x in ends):
        said += "\nA paired- token is a computer's own: hostbox connect pairs it again."
    print(said, file=sys.stderr if args.json else sys.stdout)
    if not args.yes and not sys.stdin.isatty():
        args.parser.error("revoke --made-by needs --yes when stdin is not a terminal")
    asked = args.yes or input(f"Revoke these {len(ends)}? [y/N] ")
    if asked is not True and asked.strip().lower() not in ("y", "yes"):
        print("Nothing was revoked.", file=sys.stderr)
        return 1
    if there:
        flags = [*stop, "--yes", "--made-by", by["id"]]
        done = on_the_host(host, "revoke", flags, owner=False)["tokens"]
    else:
        done = [client.revoke_token(x["id"], args.stop) for x in ends]
    show(args, {"tokens": done}, f"Revoked {', '.join(x['name'] for x in done)}")
    return 0


def ended_here(host: str | None, x: dict) -> bool:
    """A credential the host says this revoke ended, over SSH, is forgotten here
    when it is the one this host's file keeps, at this address."""
    place = host and load(host).get("owner")
    if not place or x["scope"] != "owner" or place.partition(":")[2] != x["name"]:
        return False
    if os.environ.get("HOSTBOX_TOKEN", "").strip():
        return False  # An agent token given this way: the credential is not read.
    kept = keychain.read(place)
    if kept and keychain.elsewhere(kept, load(host), own=True):
        return False
    return bool(forgot(host, place))


GONE = ", and this computer no longer holds it"


def forgot(host: str, place: str) -> dict:
    """The host answers a credential that revoked itself invalid_key, as it does
    any request whose token ended during it, and as_owner had just found it
    live at the address kept with it: so it ended, and is forgotten here."""
    with choosing():
        saved = load(host)
        if saved.get("owner") == place:
            save(host, **{k: v for k, v in saved.items() if k != "owner"})
    keychain.forget(place)
    return {"name": place.partition(":")[2]}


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
        file.flush()
        os.fsync(file.fileno())
    os.replace(fresh, path)
    durable.sync(path.parent)
    said = f"A new owner token is in {path}. Paired clients pair again."
    show(args, {"path": str(path)}, said)
