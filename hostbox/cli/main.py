from __future__ import annotations

import json
import shlex
import signal
import sys
from typing import TYPE_CHECKING

from hostbox.cli.parser import build
from hostbox.cli.terminal import inert
from hostbox.dirs import dirs

if TYPE_CHECKING:
    from hostbox.client.client import HostboxError

NO_TOKEN = (
    "no token: run hostbox connect, set HOSTBOX_TOKEN, or run hostbox up to make {}"
)
CONNECT = "; or run hostbox connect to save a host"
NO_ACCESS = "no access to {}: this takes root on this host, so try sudo"
USAGE, AUTH, NOT_FOUND, LIMIT, RETRYABLE = 2, 3, 4, 5, 75


def exit_code(error: HostboxError) -> int:
    status = error.status or 0
    if status in (401, 403):
        return AUTH
    if status == 404:
        return NOT_FOUND
    if status == 429 or error.code == "spec_not_allowed":
        return LIMIT
    if status == 400:
        return USAGE
    return RETRYABLE if error.retryable or status >= 500 else 1


def explain(error: HostboxError) -> str:
    missing = error.code == "missing_key"
    message = NO_TOKEN.format(dirs().config / "token") if missing else error.message
    ids = (error.error.get(k) for k in ("requestId", "operationId"))
    return inert(f"hostbox: {message} ({', '.join(filter(None, (error.code, *ids)))})")


def leave(number: int, _) -> None:
    raise SystemExit(128 + number)


def failed(error: HostboxError, args) -> int:
    if args.json:
        print(json.dumps({"error": error.error}, indent=2))
    else:
        print(explain(error), file=sys.stderr)
    return exit_code(error)


def as_root(argv: list[str], host: str | None) -> str:
    """The command again under sudo, where HOME holds no saved host."""
    kept: list[str] = []
    for word in argv:
        if host and word == host and kept[-1:] == ["--host"]:
            kept.pop()
        elif word != f"--host={host}":
            kept.append(word)
    return shlex.join(["sudo", "hostbox", *kept])


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if sys.platform == "darwin":
        from hostbox.host import opt

        opt.on_path()
    args = build(argv).parse_args(argv)
    # Only now, so --help and a usage error import no client.
    # httpx imports its own command line, and with it click, rich, and pygments
    # wherever they are installed, 4 to 30 ms. This process is hostbox's command
    # and never runs httpx's; a program that imports the client is left alone.
    sys.modules.setdefault("httpx._main", None)
    from hostbox.cli import acting
    from hostbox.client.client import HostboxError, made_here
    from hostbox.client.hosts import chosen, reach, saved

    try:
        if args.here:
            return args.run(None, args) or 0
        # Read once: a command that asked again could be answered about another host.
        host = args.chosen = chosen(args.host)
        if host:
            signal.signal(signal.SIGTERM, leave)
            signal.signal(signal.SIGHUP, leave)
        typed, agent = as_root(argv, args.host), getattr(args, "agent", False)
        with reach(host, typed, agent) as client:
            acting.choose(client, args)
            code = args.run(client, args) or 0
            acting.made(args, code)
            return code
    except HostboxError as error:
        if error.code == "host_unavailable" and not args.here and not saved():
            error.message = error.error["message"] = error.message + CONNECT
        return failed(error, args)
    except PermissionError as why:
        said = made_here("permission_denied", NO_ACCESS.format(why.filename), False)
        return failed(HostboxError(said, 403), args)
    except KeyboardInterrupt:
        print("hostbox: interrupted; an accepted operation goes on", file=sys.stderr)
        return 1
