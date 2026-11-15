import json
import re
import secrets
import sys
import webbrowser
from argparse import ArgumentTypeError
from getpass import getpass
from itertools import chain, count
from urllib.parse import urlsplit

from hostbox.cli.commands import show, table
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import NAME, choosing, client_at, listing, load, mark, save
from hostbox.client.tunnel import ADDRESS, HERE, fetch_code, in_lima, parse_ssh

TARGETS = "a target is ssh://USER@ADDR, https://NAME, or local"
TOKEN = re.compile(r"hba_[A-Za-z0-9_-]{43}")
INSTALL_ID = re.compile(r"[\x21-\x7e]{1,128}")
NOT_HOSTBOX = "this is not a hostbox host; nothing was saved"
NO_SIGN = "sudo hostbox pair on the host"
NO_CODE = 'no code: run "sudo hostbox pair" on the host, then give it with --pair'


def https_address(text: str) -> str:
    parts = urlsplit(text)
    host, _ = parts.hostname or "", parts.port
    extra = parts.username or parts.password or parts.query or parts.fragment
    if parts.scheme != "https" or extra or parts.path not in ("", "/"):
        raise ValueError(TARGETS)
    if not ADDRESS.fullmatch(host):
        raise ValueError(TARGETS)
    return f"https://{parts.netloc}"


def target(text: str) -> str:
    try:
        if text.startswith("ssh://"):
            parse_ssh(text)
            return text
        return text if text == "local" else https_address(text)
    except ValueError as why:
        raise ArgumentTypeError(TARGETS) from why


def host_name(text: str) -> str:
    if NAME.fullmatch(text):
        return text
    raise ArgumentTypeError("a host name is letters, digits, dots, and dashes")


def cleaned(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", text)


def open_to(install_id: str, name: str) -> bool:
    try:
        return load(name).get("install_id") == install_id
    except HostboxError:
        return True
    except (ValueError, OSError):
        return False


def default_name(hostname: str, install_id: str, asked: str | None) -> str:
    if asked:
        return asked
    name = cleaned(hostname).strip("._-")[:48] or "host"
    suffixed = f"{name}-{cleaned(install_id[:8])}"
    numbered = (f"{suffixed}-{n}" for n in count(2))
    candidates = chain((name, suffixed), numbered)
    return next(each for each in candidates if open_to(install_id, each))


def code_for(args) -> str:
    if args.pair:
        return args.pair
    if args.target.startswith("ssh://"):
        return fetch_code(parse_ssh(args.target))
    typed = getpass("Pairing code: ") if sys.stdin.isatty() else sys.stdin.readline()
    if code := typed.strip():
        return code
    raise HostboxError(made_here("bad_request", NO_CODE, False), 400)


def paired(there: Client, code: str, machine: str | None) -> dict:
    try:
        answer = there.pair(code, machine)
        hostname = answer["hostname"]
        fits = TOKEN.fullmatch(answer["token"]) and isinstance(hostname, str)
        if fits and INSTALL_ID.fullmatch(answer["installId"]):
            return answer
    except (ValueError, KeyError, TypeError):
        pass
    raise HostboxError(made_here("internal", NOT_HOSTBOX, False))


def minted(client: Client, machine: str | None) -> dict:
    scope = {} if machine is None else {"scope": "machine", "machineId": machine}
    name = f"local-{secrets.token_hex(5)}"
    return {"token": client.create_token({"name": name} | scope)["token"]}


def connect(_: None, args) -> None:
    if args.target == "local":
        client = Client.from_env()
        answer, address = client.host() | minted(client, args.machine), client.url
        hostname = "local"
    else:
        code = code_for(args)
        with client_at(args.target) as there:
            answer, address = paired(there, code, args.machine), args.target
        hostname = answer["hostname"]
    with choosing():
        name = default_name(hostname, answer["installId"], args.name)
        pin = {"scope": "host"} if args.machine is None else {"machine": args.machine}
        save(name, address, answer["token"], answer["installId"], **pin)
        mark(name)
    pinned = [] if args.machine is None else ["--machine", args.machine]
    entry = {"command": "hostbox", "args": ["mcp", "--host", name, *pinned]}
    text = f"Connected to {name}, now the default host. For an MCP client:\n"
    saved = {"name": name, "address": address, "mcp": entry}
    show(args, saved, text + json.dumps(entry))


def pair(client: Client, args) -> None:
    made = client.make_pair_code()
    show(args, made, made["code"])
    if not args.json:
        print(f"Works once, until {made['expiresAt']}.", file=sys.stderr)


def open_page(client: Client, args) -> None:
    """The fragment carries the code: a browser never sends it to a server."""
    if client.tunneled:
        said = (
            "a browser cannot use an ssh:// host's tunnel: run hostbox pair on "
            "that host, forward its port with ssh -L 8817:127.0.0.1:8817 <host>, "
            "and go to http://127.0.0.1:8817/#<code>"
        )
        raise HostboxError(made_here("bad_request", said, False))
    page = f"{client.url.rstrip('/')}/"
    try:
        signed = f"{page}#{client.make_pair_code()['code']}"
    except HostboxError as error:
        if error.code != "permission_denied":
            raise
        signed = page
        if code := from_the_vm(getattr(args, "chosen", None)):
            signed = f"{page}#{code}"
        else:
            said = f"not signed in: {error.message}; give the page a code from"
            print(f"{said} {NO_SIGN}", file=sys.stderr)
    if not webbrowser.open(signed):
        said = f"no browser opened; go to {page}"
        raise HostboxError(made_here("bad_request", said, False))
    show(args, {"url": page}, f"Opened {page}")


def from_the_vm(host: str | None) -> str | None:
    """The owner token of a Mac's host stays in its virtual machine, so the code
    comes from there, as hostbox token create runs there."""
    if not host or not (lima := load(host).get("lima")):
        return None
    status, out, _ = in_lima(lima, "sudo", "hostbox", "pair", f"--host={HERE}")
    code = out.strip().splitlines()[-1:] if status == 0 else []
    return code[0] if code else None


def hosts(_: None, args) -> None:
    found = listing()
    rows = [("", "NAME", "ADDRESS")]
    rows += [("*" if x["default"] else "", x["name"], x["address"] or "unreadable")
             for x in found]  # fmt: skip
    text = table(rows) if found else "No hosts. Run hostbox connect to save one."
    show(args, {"hosts": found}, text)


def use(_: None, args) -> None:
    with choosing():
        mark(args.name)
    show(args, {"name": args.name}, f"A command with no --host now uses {args.name}.")
