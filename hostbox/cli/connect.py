import json
import re
import secrets
import sys
import webbrowser
from argparse import ArgumentTypeError
from getpass import getpass
from itertools import chain, count
from urllib.parse import urlsplit

from hostbox.cli.commands import show
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import NAME, choosing, client_at, load, save
from hostbox.client.tunnel import ADDRESS, fetch_code, parse_ssh

TARGETS = "a target is ssh://USER@ADDR, https://NAME, or local"
TOKEN = re.compile(r"hba_[A-Za-z0-9_-]{43}")
INSTALL_ID = re.compile(r"[\x21-\x7e]{1,128}")
NOT_HOSTBOX = "this is not a hostbox host; nothing was saved"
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
        save(name, address, answer["token"], answer["installId"])
    pinned = [] if args.machine is None else ["--machine", args.machine]
    entry = {"command": "hostbox", "args": ["mcp", "--host", name, *pinned]}
    text = f"Connected to {name}. Use --host {name}. For an MCP client:\n"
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
    if not webbrowser.open(signed):
        said = f"no browser opened; go to {page}"
        raise HostboxError(made_here("bad_request", said, False))
    show(args, {"url": page}, f"Opened {page}")
