import json
import re
import secrets
import sys
import webbrowser
from argparse import ArgumentTypeError
from contextlib import contextmanager
from getpass import getpass
from itertools import chain, count
from urllib.parse import urlsplit

from hostbox.cli.commands import show, table
from hostbox.cli.tokens import answered, still_made
from hostbox.client import keychain
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import (
    NAME,
    choosing,
    client_at,
    listing,
    load,
    mark,
    path_of,
    save,
)
from hostbox.client.tunnel import ADDRESS, HERE, fetch_code, in_lima, on_host, parse_ssh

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
    return hostboxs(lambda: there.pair(code, machine))


def hostboxs(asked) -> dict:
    try:
        answer = asked()
        hostname = answer["hostname"]
        fits = TOKEN.fullmatch(answer["token"]) and isinstance(hostname, str)
        if fits and INSTALL_ID.fullmatch(answer["installId"]):
            return answer
    except (ValueError, KeyError, TypeError):
        pass
    raise HostboxError(made_here("internal", NOT_HOSTBOX, False))


@contextmanager
def as_owner(args):
    """One sudo on the host makes a credential of scope owner, which makes this
    computer's agent token over the tunnel and then goes to the keychain. A step
    after the sudo that fails revokes both, so nothing it made stays live."""
    handle, agent = f"owner-{secrets.token_hex(5)}", f"paired-{secrets.token_hex(5)}"
    words = ("token", "create", f"--host={HERE}", "--json", "--owner", "--", handle)
    status, out, said = on_host(parse_ssh(args.target), "sudo", "hostbox", *words)
    value = (answered(status, out) or {}).get("token", "")
    if not TOKEN.fullmatch(value):
        why = said.splitlines()[-1] if said else f"it exited {status}"
        instead = "connect without --owner, and each owner verb asks for sudo"
        raise HostboxError(made_here("host_unavailable", f"{why}; {instead}", False))
    place = None
    try:
        with client_at(args.target, value) as there:
            answer = hostboxs(lambda: there.host() | minted(there, args.machine, agent))
        kept = keychain.Kept(value, args.target, answer["installId"])
        place, said = keychain.keep(handle, kept)
        if said:
            print(said, file=sys.stderr)
        yield answer, place
    except BaseException:
        if place:
            keychain.forget(place)
        why = revoked(args.target, value, agent, handle)
        live = f"{agent} and {handle} may be live on the host: {why}. "
        live += "sudo hostbox token revoke NAME ends each there"
        done = f"Revoked {agent} and {handle}, which it made."
        print(live if why else done, file=sys.stderr)
        raise


def minted(client: Client, machine: str | None, name: str | None = None) -> dict:
    scope = {} if machine is None else {"scope": "machine", "machineId": machine}
    name = name or f"local-{secrets.token_hex(5)}"
    return {"token": client.create_token({"name": name} | scope)["token"]}


def connect(_: None, args) -> None:
    if args.owner and not args.target.startswith("ssh://"):
        said = "--owner needs an ssh:// target, whose sudo makes the credential"
        raise HostboxError(made_here("bad_request", said, False), 400)
    if args.target == "local":
        client = Client.from_env()
        answer, address = client.host() | minted(client, args.machine), client.url
        hostname = "local"
    elif args.owner:
        with as_owner(args) as (answer, place):
            return saved_as(args, answer, args.target, answer["hostname"], place)
    else:
        code = code_for(args)
        with client_at(args.target) as there:
            answer, address = paired(there, code, args.machine), args.target
        hostname = answer["hostname"]
    saved_as(args, answer, address, hostname)


def saved_as(args, answer, address: str, hostname: str, place=None) -> None:
    with choosing():
        name = default_name(hostname, answer["installId"], args.name)
        pin = {"scope": "host"} if args.machine is None else {"machine": args.machine}
        pin |= {"owner": place} if place else {}
        left, said = ending(saved_or_none(name) or {})
        pin |= {"owner_left": left} if left else {}
        save(name, address, answer["token"], answer["installId"], **pin)
        mark(name)
    for line in said:
        print(line, file=sys.stderr)
    pinned = [] if args.machine is None else ["--machine", args.machine]
    entry = {"command": "hostbox", "args": ["mcp", "--host", name, *pinned]}
    text = f"Connected to {name}, now the default host. "
    if place:
        text += "As its owner: every command on this computer but hostbox mcp, "
        text += "unless HOSTBOX_TOKEN holds an agent token. "
    text += "For an MCP client:\n"
    saved = {"name": name, "address": address, "mcp": entry}
    show(args, saved, text + json.dumps(entry))


def pair(client: Client, args) -> None:
    made = client.make_pair_code()
    show(args, made, made["code"])
    if not args.json:
        print(f"Works once, until {made['expiresAt']}.", file=sys.stderr)


def open_page(client: Client, args, path: str = "/") -> None:
    """The fragment carries the code: a browser never sends it to a server."""
    if client.tunneled:
        said = (
            "a browser cannot use an ssh:// host's tunnel: run hostbox pair on "
            "that host, forward its port with ssh -L 8817:127.0.0.1:8817 <host>, "
            f"and go to http://127.0.0.1:8817{path}#<code>"
        )
        raise HostboxError(made_here("bad_request", said, False))
    page = f"{client.url.rstrip('/')}{path}"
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


def saved_or_none(name: str) -> dict | None:
    try:
        return load(name)
    except (HostboxError, ValueError, OSError):
        return None


def credentials(saved: dict) -> list[str]:
    """The place of each owner credential a saved host names: its own, then
    each that a later connect replaced and could not revoke."""
    left = [x for x in saved.get("owner_left", []) if isinstance(x, str)]
    return ([saved["owner"]] if "owner" in saved else []) + left


def ending(saved: dict) -> tuple[list[str], list[str]]:
    """Ends each through the address kept with it, and no other: those left,
    and what to say."""
    left, said = [], []
    for place in credentials(saved):
        done, line = ended(saved, place, place == saved.get("owner"))
        left += [place] * (done is False)
        said.append(line)
    return left, said


def revoked(address: str, value: str | None, *names: str, said=None) -> str | None:
    """Revokes each name with the credential, its own name last: None when each
    revoke happened, or else why not. Its own revoke answers invalid_key, as one
    that had ended already does, and a name it never made is not_found. said
    gains what the credential made that stays live."""
    if not value:
        return "this computer no longer holds the credential"
    try:
        with client_at(address, value) as there:
            if said is not None:
                said.append(left_made(there, names[-1]))
            for name in names:
                try:
                    there.revoke_token(name)
                except HostboxError as error:
                    if error.code != "not_found":
                        raise
    except HostboxError as error:
        if error.code == "quota_exceeded":
            wait = error.error["retryAfterSeconds"] or 60
            return f"the host refuses tokens for {wait}s, so it cannot tell; try then"
        return None if error.code == "invalid_key" else error.message
    return None


def left_made(there: Client, handle: str) -> str:
    try:
        found = there.made_by(handle)
    except HostboxError as error:
        return f"Which tokens it made is unknown: {error.message}."
    return still_made(found, "sudo hostbox {} on the host")


def ended(saved: dict, place: str, own: bool) -> tuple[bool | None, str]:
    """The owner credential revokes itself, and only then is forgotten here.
    One the file may not send is left alone: None."""
    handle, kept = place.partition(":")[2], keychain.read(place)
    if kept and (why := keychain.elsewhere(kept, saved, own)):
        ends = f"sudo hostbox token revoke {handle} there ends it"
        return None, f"The owner credential {handle} {why}, so it stays here. {ends}."
    address, note = kept.address if kept else "", []
    if why := revoked(address, kept and kept.token, handle, said=note):
        ends = f"sudo hostbox token revoke {handle} on the host ends it"
        return False, f"the owner credential {handle} may be live: {why}. {ends}"
    keychain.forget(place)
    said = f"Revoked the owner credential {handle} on the host."
    return True, " ".join([said, *note])


def forget(_: None, args) -> None:
    """The agent token stays live on the host until hostbox token revoke ends it."""
    with choosing():
        saved, said = load(args.name), f"Removed {args.name} from this computer."
        left, lines = ending(saved)
        more = " ".join(lines)
        if left and not args.force:
            kept = {k: v for k, v in saved.items() if k != "owner_left"}
            if rest := [x for x in left if x != saved.get("owner")]:
                kept["owner_left"] = rest
            if saved.get("owner") not in left:
                kept.pop("owner", None)
            save(args.name, **kept)
            more += f"; kept {args.name}: hostbox hosts rm --force forgets it anyway"
            raise HostboxError(made_here("host_unavailable", more, True))
        for place in left:
            keychain.forget(place)
        if left:
            print(more, file=sys.stderr)
        path_of(args.name).unlink()
    show(args, {"name": args.name}, said if left else f"{said} {more}".strip())


def use(_: None, args) -> None:
    with choosing():
        mark(args.name)
    show(args, {"name": args.name}, f"A command with no --host now uses {args.name}.")
