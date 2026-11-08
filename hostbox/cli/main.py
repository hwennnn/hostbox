import json
import os
import signal
import sys

from hostbox.cli.parser import build
from hostbox.cli.terminal import inert
from hostbox.client.client import HostboxError, made_here
from hostbox.client.hosts import reach
from hostbox.dirs import dirs

NO_TOKEN = (
    "no token: run hostbox connect, set HOSTBOX_TOKEN, or run hostbox up to make {}"
)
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


def main(argv: list[str] | None = None) -> int:
    args = build().parse_args(argv)
    try:
        if args.here:
            return args.run(None, args) or 0
        host = args.host or os.environ.get("HOSTBOX_HOST") or None
        if host:
            signal.signal(signal.SIGTERM, leave)
            signal.signal(signal.SIGHUP, leave)
        with reach(host) as client:
            return args.run(client, args) or 0
    except HostboxError as error:
        return failed(error, args)
    except PermissionError as why:
        said = made_here("permission_denied", NO_ACCESS.format(why.filename), False)
        return failed(HostboxError(said, 403), args)
    except KeyboardInterrupt:
        print("hostbox: interrupted; an accepted operation goes on", file=sys.stderr)
        return 1
