import json
import os
import re
import secrets
import stat
import sys
import webbrowser
from argparse import ArgumentTypeError, Namespace
from contextlib import contextmanager, suppress
from functools import partial
from getpass import getpass
from itertools import chain, count
from pathlib import Path
from subprocess import DEVNULL, Popen
from time import sleep, time
from urllib.parse import urlsplit

from hostbox.cli import clients as mcp_clients
from hostbox.cli.acting import ends_soon
from hostbox.cli.commands import piped_text, show, table
from hostbox.cli.tokens import answered, still_made
from hostbox.client import keychain, tunnel
from hostbox.client.client import (
    Client,
    HostboxError,
    local_endpoint,
    made_here,
    plain_loopback,
    uncertain,
)
from hostbox.client.hosts import (
    NAME,
    choosing,
    client_at,
    listing,
    load,
    mark,
    path_of,
    same_server,
    save,
)
from hostbox.client.tunnel import ADDRESS, HERE, fetch_code, in_lima, on_host, parse_ssh
from hostbox.host import mac

TARGETS = "a target is ssh://USER@ADDR, https://NAME, or local"
TOKEN = re.compile(r"hba_[A-Za-z0-9_-]{43}")
INSTALL_ID = re.compile(r"[\x21-\x7e]{1,128}")
NOT_HOSTBOX = "this is not a hostbox host; nothing was saved"
NO_SIGN = "sudo hostbox pair on the host"
PAIR_AGAIN = 'run "sudo hostbox pair" on the host, then give it with --pair'
NO_CODE = f"no code: {PAIR_AGAIN}"
NOT_A_CODE = f"a pairing code is UTF-8 text; {PAIR_AGAIN}"
CODE_SECONDS = 600  # a pairing code's life, after which its page holds nothing
SENDS_ON = (
    '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">'
    "<title>hostbox</title><script>location.replace(%s)</script>\n"
)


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
    except HostboxError:  # missing, or torn: a torn one is kept unless named
        return not path_of(name).exists()
    except OSError:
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
    if sys.stdin.isatty():
        typed = getpass("Pairing code: ")
    else:
        typed = piped_text(NOT_A_CODE, line=True)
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


SSH = "connect without --owner, and each owner verb asks for sudo"
MAC = "hostbox up starts the virtual machine, then hostbox connect local"
OLDER = "hostbox host install --from TARBALL brings it a release that makes one"
WHERE = "sudo hostbox {} on the host"


@contextmanager
def as_owner(args, address: str, run, instead: str, kept: str | None = None):
    """One root command on the host makes a credential of scope owner, which
    makes this computer's agent token over the tunnel, unless it keeps the live
    one given, and then goes to the keychain. A step after the root command that
    fails revokes both, so nothing it made stays live."""
    handle, agent = f"owner-{secrets.token_hex(5)}", f"paired-{secrets.token_hex(5)}"
    words = ("token", "create", f"--host={HERE}", "--json", "--owner", "--", handle)
    status, out, said = run("sudo", "hostbox", *words)
    value = (answered(status, out) or {}).get("token", "")
    if not TOKEN.fullmatch(value):
        why = said.splitlines()[-1] if said else f"it exited {status}"
        raise HostboxError(made_here("host_unavailable", f"{why}; {instead}", False))
    place, made = None, (handle,) if kept else (agent, handle)
    try:
        with client_at(address, value) as there:
            mint = partial(minted, there, args.machine, agent)
            token = (lambda: {"token": kept}) if kept else mint
            answer = hostboxs(lambda: there.host() | token())
        kept_with = keychain.Kept(value, address, answer["installId"])
        place, said = keychain.keep(handle, kept_with)
        if said:
            print(said, file=sys.stderr)
        yield answer, place
    except BaseException:
        if place:
            keychain.forget(place)
        why, each = revoked(address, value, *made), " and ".join(made)
        live = f"{each} may be live on the host: {why}. "
        live += "sudo hostbox token revoke NAME ends each there"
        done = f"Revoked {each}, which it made."
        print(live if why else done, file=sys.stderr)
        raise


def minted(client: Client, machine: str | None, name: str | None = None) -> dict:
    scope = {} if machine is None else {"scope": "machine", "machineId": machine}
    name = name or f"local-{secrets.token_hex(5)}"
    return {"token": client.create_token({"name": name} | scope)["token"]}


def unverified_alias() -> HostboxError:
    said = (
        "cannot verify local pairing. Check the local entry in hostbox hosts ls, "
        "the host selectors and, on a Mac, the virtual machine's forwarded port"
    )
    return HostboxError(made_here("bad_request", said, False), 400)


def local_entry() -> dict:
    try:
        path_of("local").lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise unverified_alias() from None
    try:
        return load("local")
    except HostboxError as error:
        if isinstance(error.__cause__, FileNotFoundError):
            raise unverified_alias() from None
        detail = made_here("bad_request", error.message, False)
        raise HostboxError(detail, 400) from None
    except OSError:
        raise unverified_alias() from None


def local_alias() -> dict:
    saved = local_entry()
    if saved and not plain_loopback(saved["address"]):
        raise unverified_alias()
    return saved


def the_mac(name: str | None) -> dict:
    """A Mac is known by the virtual machine its install made, whatever is
    saved, and the host saved for it, whose lima channel is root in it."""
    status, output, _ = tunnel.ran([*mac.LIST])
    try:
        vms = [json.loads(x) for x in output.splitlines() if x] if status == 0 else []
    except ValueError:
        raise unverified_alias() from None
    if not all(isinstance(vm, dict) for vm in vms):
        raise unverified_alias()
    matches = [vm for vm in vms if vm.get("name") == mac.NAME]
    if not matches:
        if "lima" in local_entry():
            raise unverified_alias()
        return {}
    if len(matches) != 1 or not isinstance(matches[0].get("config"), dict):
        raise unverified_alias()
    vm = matches[0]
    if vm["config"].get("message") != mac.MADE:
        raise unverified_alias()
    if name not in (None, "local"):
        said = "this Mac's virtual machine is saved once, as local, the name its "
        said += "install and its hints use: hostbox connect local, with no --name"
        raise HostboxError(made_here("bad_request", said, False), 400)
    saved = local_alias()
    if saved and saved.get("lima") != mac.NAME:
        raise unverified_alias()
    forwards = vm["config"].get("portForwards")
    if not isinstance(forwards, list) or not forwards or len(forwards) > 2:
        raise unverified_alias()
    if not all(isinstance(rule, dict) for rule in forwards):
        raise unverified_alias()
    if len(forwards) == 2 and not mac.FORWARDS[1].items() <= forwards[1].items():
        raise unverified_alias()
    rule = forwards[0]
    port = rule.get("hostPort")
    if (rule.get("guestPort") != mac.PORT or type(port) is not int
            or not 0 < port <= 65535 or rule.get("ignore")
            or not mac.LOOPBACK.items() <= rule.items()):
        raise unverified_alias()
    address = f"http://127.0.0.1:{port}"
    if saved and not same_server(saved["address"], address):
        raise unverified_alias()
    return saved | {"address": address, "lima": mac.NAME, "status": vm.get("status")}


def answers(address: str, token: str, place: str | None = None) -> bool:
    try:
        with client_at(address, token, place) as there:
            there.host()
    except HostboxError:
        return False
    return True


def on_the_mac(args, found: dict) -> None:
    """On a Mac the owner sits at the host, and root in its virtual machine is
    theirs with no prompt, so connect local pairs the owner, keeping the agent
    token that still answers, so the machines its agent made stay its own."""
    if found["status"] != "Running":
        said = f"the virtual machine {mac.NAME} is {found['status']}; {MAC}"
        raise HostboxError(made_here("host_unavailable", said, False))
    token, same = found.get("token"), args.machine is None and "machine" not in found
    kept = token if token and same and answers(found["address"], token) else None
    paired_mac(args, found, partial(in_lima, found["lima"]), kept)


def paired_mac(args, found: dict, run, kept: str | None) -> None:
    """Each of the two that still answers is kept, and only what does not is
    made: the owner credential through the virtual machine's own SSH, pinned to
    the host key read through Lima's shell."""
    address, lima, place = found["address"], found["lima"], live_owner(found)
    if place:
        held, name = keychain.read(place), f"paired-{secrets.token_hex(5)}"
        with client_at(held.address, held.token, place) as there:
            token = {"token": kept} if kept else minted(there, args.machine, name)
            answer = hostboxs(lambda: there.host() | token)
            try:
                reaches(address, answer)
            except HostboxError:
                if not kept:
                    there.revoke_token(name)
                raise
        return saved_as(args, answer, address, "local", place, bool(kept), lima=lima)
    run("sudo", "sh", "-c", mac.KEEP_KEYS)  # The key pinned next lasts past a boot.
    status, out, said = run("cat", tunnel.KEY_FILE)
    if status != 0 or not tunnel.HOST_KEY.fullmatch(key := " ".join(out.split()[:2])):
        why = f"the virtual machine's SSH host key is unreadable: {said or out}"
        raise HostboxError(made_here("host_unavailable", f"{why}; {MAC}", False))
    with as_owner(args, f"lima://{lima}#{key}", run, OLDER, kept) as (answer, place):
        reaches(address, answer)
        saved_as(args, answer, address, "local", place, lima=lima, kept=bool(kept))


def live_owner(saved: dict) -> str | None:
    """The place of a Mac's owner credential while it answers and is not
    within RENEW_DAYS of its end."""
    place = saved.get("owner")
    held = place and keychain.read(place)
    if not held or keychain.elsewhere(held, saved, own=True):
        return None
    try:
        with client_at(held.address, held.token, place) as there:
            found = there.made_by(place.partition(":")[2])
    except HostboxError:
        return None
    return None if ends_soon(found) else place


def renew(host: str, saved: dict) -> str:
    """A Mac's owner credential near its end, or past it, is made again as
    connect local makes it, through limactl shell, keeping the agent token, and
    the old one is revoked, or recorded as owner_left. One command renews at a
    time, and one that waited takes what the other made. The new value."""
    with choosing(".renew"):
        now = saved_or_none(host) or {}
        if now.get("owner") != saved.get("owner") and (place := live_owner(now)):
            return keychain.read(place).token
        if not (found := the_mac(host)):
            said = f"limactl lists no virtual machine {mac.NAME} that an install made"
            raise HostboxError(made_here("host_unavailable", said, False))
        # A renewal leaves the default host where it was.
        args = Namespace(name=host, machine=None, quiet=True, default=False)
        on_the_mac(args, found)
        return keychain.read(load(host)["owner"]).token


def reaches(address: str, answer: dict) -> None:
    """The address saved, where hostbox mcp sends the agent token, reaches the
    install the virtual machine's own SSH reached, as the install checks."""
    said, install = f"another hostboxd answers at {address}", answer["installId"]
    try:
        with client_at(address, answer["token"]) as there:
            if there.host().get("installId") == install:
                return
    except HostboxError as error:
        if error.code != "invalid_key":
            said = f"{address} does not reach install {install}: {error.message}"
    said += "; check the virtual machine’s forwarded port and host selection"
    raise HostboxError(made_here("host_unavailable", said, False))


def connect(_: None, args) -> int | None:
    adds = args.add_to is not None or args.remove_from
    if args.check and (args.target or adds or args.dry_run):
        said = "--check changes nothing and takes no target: run it alone"
        raise HostboxError(made_here("bad_request", said, False), 400)
    if args.check:
        return mcp_clients.check(args)
    said = "--dry-run takes no target: connect first" if args.target else "no target"
    if args.dry_run if args.target else not adds:
        raise HostboxError(made_here("bad_request", f"{said}; {TARGETS}", False), 400)
    if args.target:
        joined(args)
    if adds:
        mcp_clients.change(args, quiet=bool(args.target))


def joined(args) -> None:
    inherited = os.environ.get("HOSTBOX_URL", "")
    if args.target == "local" and (
        os.environ.get("HOSTBOX_HOST", "") not in ("", "local")
        or (inherited and not plain_loopback(inherited))
    ):
        raise uncertain()
    found = the_mac(args.name) if args.target == "local" else {}
    named_local = os.environ.get("HOSTBOX_HOST") == "local"
    if not found and args.target == "local" and named_local:
        saved = local_alias()
        if saved and ("lima" in saved or not local_endpoint(saved["address"])):
            raise uncertain()
    if args.owner and not args.target.startswith("ssh://") and not found:
        said = "--owner needs an ssh:// target, whose sudo makes the credential, "
        said += "or a Mac's local"
        raise HostboxError(made_here("bad_request", said, False), 400)
    if found:
        if not plain_loopback(found["address"]) or (
            inherited and not same_server(inherited, found["address"])
        ):
            raise uncertain()
        return on_the_mac(args, found)
    if args.target == "local":
        client = Client.from_env(local=True)
        answer, address = client.host() | minted(client, args.machine), client.url
        hostname = "local"
    elif args.owner:
        run = partial(on_host, parse_ssh(args.target))
        with as_owner(args, args.target, run, SSH) as (answer, place):
            return saved_as(args, answer, args.target, answer["hostname"], place)
    else:
        code = code_for(args)
        with client_at(args.target) as there:
            answer, address = paired(there, code, args.machine), args.target
        hostname = answer["hostname"]
    saved_as(args, answer, address, hostname)


def saved_as(args, answer, address, hostname, place=None, kept=False, **more):
    """A kept agent token was made by the credential this replaces, so what that
    one made is not counted, and on a Mac what ends it runs from the Mac."""
    with choosing():
        # A Mac's virtual machine has one saved host, named as its install names it.
        asked = "local" if "lima" in more else args.name
        name = default_name(hostname, answer["installId"], asked)
        pin = {"scope": "host"} if args.machine is None else {"machine": args.machine}
        pin |= ({"owner": place} if place else {}) | more
        where = "hostbox {}" if "lima" in more else WHERE
        left, said = ending(saved_or_none(name) or {}, place, where, not kept)
        pin |= {"owner_left": left} if left else {}
        save(name, address, answer["token"], answer["installId"], **pin)
        if getattr(args, "default", True):
            mark(name)
    for line in said:
        print(line, file=sys.stderr)
    if getattr(args, "quiet", False):
        return
    pinned = [] if args.machine is None else ["--machine", args.machine]
    entry = {"command": mcp_clients.program()}
    entry["args"] = ["mcp", "--host", name, *pinned]
    text = f"Connected to {name}, now the default host. "
    if place:
        text += "As its owner: every command on this computer but hostbox mcp, "
        text += "unless HOSTBOX_TOKEN holds an agent token. "
    elif args.target == "local" and args.machine is None:
        text += "With HOSTBOX_TOKEN unset, a shell that can read the owner token "
        text += "and verify the daemon acts as the owner except for hostbox mcp. "
        text += "Other shells and hostbox "
        text += "mcp use the saved agent token, which sees only machines it makes. "
    text += "For an MCP client:\n"
    saved = {"name": name, "address": address, "mcp": entry}
    show(args, saved, text + json.dumps(entry))


def pair(client: Client, args) -> None:
    made = client.make_pair_code()
    show(args, made, made["code"])
    if not args.json:
        print(f"Works once, until {made['expiresAt']}.", file=sys.stderr)


def open_page(client: Client, args, path: str = "/") -> None:
    """The fragment carries the code: a browser never sends it to a server. An
    ssh:// host's page is on a loopback port this command serves until Ctrl-C."""
    page = f"{client.url.rstrip('/')}{path}"
    served = client.tunneled and not client.lima
    try:
        signed = f"{page}#{client.make_pair_code()['code']}"
    except HostboxError as error:
        if error.code != "permission_denied":
            raise
        signed = page
        code, why = from_the_host(getattr(args, "chosen", None))
        if code:
            signed = f"{page}#{code}"
        elif served:  # no one could sign in to the page: serve nothing
            said = f"no code from the host: {why or error.message}; run {NO_SIGN}"
            raise HostboxError(made_here("bad_request", said, False)) from None
        else:
            said = f"not signed in: {error.message}; give the page a code from"
            print(f"{said} {NO_SIGN}", file=sys.stderr)
    if served:
        page, signed = map(client.transport.for_a_browser, (page, signed))
    address, held = handed(signed)
    opened = False
    try:
        opened = webbrowser.open(address)
        if not opened:
            said = f"no browser opened; go to {page}"
            if not served:
                raise HostboxError(made_here("bad_request", said, False))
            print(f"{said} and give it a code from {NO_SIGN}", file=sys.stderr)
        show(args, {"url": page}, f"Opened {page}")
        if served:
            serve(urlsplit(page).netloc)
    finally:
        if served or not opened:
            held.unlink(missing_ok=True)
        else:
            removed_later(held)


def handed(signed: str) -> tuple[str, Path]:
    """The browser is handed a page only this user can read, which sends it on
    to the address: any user here can read a process's arguments, so the code
    in the fragment stays out of them, and out of the page's own address."""
    folder = Path.home() / ".hostbox/open"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():  # a link's target is not this command's to change
        said = f"{folder} is a link; remove it, then run this again"
        raise HostboxError(made_here("bad_request", said, False))
    folder.chmod(0o700)
    for left in folder.glob("*.html"):  # what a killed remover or a reboot left
        with suppress(OSError):
            mine = len(left.stem) == 32 and stat.S_ISREG(left.lstat().st_mode)
            if mine and left.lstat().st_mtime < time() - CODE_SECONDS:
                left.unlink()
    held = folder / f"{secrets.token_hex(16)}.html"
    there = json.dumps(signed).translate({ord(c): f"\\u{ord(c):04x}" for c in "<>&"})
    made = os.open(held, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(made, "w") as file:
        file.write(SENDS_ON % there)
    return held.as_uri(), held


def removed_later(held: Path) -> None:
    """Once its code has ended, from a process that holds no terminal."""
    then = f"import os, time; time.sleep({CODE_SECONDS}); os.unlink({str(held)!r})"
    with suppress(OSError):  # the next run's sweep removes it instead
        Popen([sys.executable, "-I", "-c", then], stdin=DEVNULL, stdout=DEVNULL,
              stderr=DEVNULL, start_new_session=True)  # fmt: skip


def serve(here: str) -> None:
    """The port closes with the tunnel, as this command ends."""
    sys.stdout.flush()
    said = f"Serving http://{here} through SSH; the page works until Ctrl-C."
    print(said, file=sys.stderr)
    try:
        while True:
            sleep(3600)
    except KeyboardInterrupt:
        print(f"Closed http://{here}.", file=sys.stderr)


def from_the_host(host: str | None) -> tuple[str | None, str]:
    """The owner token stays on the host, so the code comes from there, as
    hostbox token create runs there: in a Mac's virtual machine, or over SSH."""
    saved = load(host) if host else {}
    pair = ("sudo", "hostbox", "pair", f"--host={HERE}")
    if lima := saved.get("lima"):
        status, out, err = in_lima(lima, *pair)
    elif saved.get("address", "").startswith("ssh://"):
        status, out, err = on_host(parse_ssh(saved["address"]), *pair)
    else:
        return None, ""
    code = out.strip().splitlines()[-1:] if status == 0 else []
    return (code[0] if code else None), " ".join(err.split())[-200:]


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


def ending(saved, keep=None, where=WHERE, count=True) -> tuple[list, list]:
    """Ends each through the address kept with it, and no other, but the one
    kept: those left, and what to say."""
    left, said = [], []
    for place in (x for x in credentials(saved) if x != keep):
        own = place == saved.get("owner")
        done, line = ended(saved, place, own, where, count)
        left += [place] * (done is False)
        said.append(line)
    return left, said


def revoked(
    address, value, *names, said=None, where=WHERE, place=None
) -> str | None:
    """Revokes each name with the credential, its own name last: None when each
    revoke happened, or else why not. Its own revoke answers invalid_key, as one
    that had ended already does, and a name it never made is not_found. said
    gains what the credential made that stays live."""
    if not value:
        return "this computer no longer holds the credential"
    try:
        with client_at(address, value, place) as there:
            if said is not None:
                said.append(left_made(there, names[-1], where))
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


def left_made(there: Client, handle: str, where: str = WHERE) -> str:
    try:
        found = there.made_by(handle)
    except HostboxError as error:
        return f"Which tokens it made is unknown: {error.message}."
    return still_made(found, where)


def ended(saved, place, own, where, count) -> tuple[bool | None, str]:
    """The owner credential revokes itself, and only then is forgotten here.
    One the file may not send is left alone: None."""
    handle, kept = place.partition(":")[2], keychain.read(place)
    ends = where.format(f"token revoke {handle}") + " ends it"
    if kept and (why := keychain.elsewhere(kept, saved, own)):
        return None, f"The owner credential {handle} {why}, so it stays here. {ends}."
    address, note = kept.address if kept else "", [] if count else None
    token = kept and kept.token
    if why := revoked(address, token, handle, said=note, where=where, place=place):
        return False, f"the owner credential {handle} may be live: {why}. {ends}"
    keychain.forget(place)
    said = f"Revoked the owner credential {handle} on the host."
    return True, " ".join([said, *(note or [])])


def forget(_: None, args) -> None:
    """The agent token stays live on the host until hostbox token revoke ends it."""
    with choosing():
        saved, said = load(args.name), f"Removed {args.name} from this computer."
        lima, where = saved.get("lima"), WHERE
        where = f"limactl shell {lima} sudo hostbox {{}}" if lima else where
        left, lines = ending(saved, where=where)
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
