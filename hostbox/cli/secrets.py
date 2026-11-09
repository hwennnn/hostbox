import sys
from getpass import getpass

from hostbox.cli.commands import confirmed, given, show, table
from hostbox.client.client import Client


def value() -> str:
    if sys.stdin.isatty():
        return getpass("Value (not shown): ")
    return sys.stdin.read().removesuffix("\n").removesuffix("\r")


def put(client: Client, args) -> None:
    body = {"value": value(), "hosts": args.hosts}
    made = client.put_secret(
        args.name, body | given(header=args.header, format=args.format)
    )
    show(args, made, f"{made['name']} stored, version {made['version']}")


def ls(client: Client, args) -> None:
    found = [
        {"name": x["name"], "hosts": x["hosts"], "version": x["version"]}
        for x in client.secrets()
    ]
    rows = [("NAME", "HOSTS", "VERSION")]
    rows += [(x["name"], ",".join(x["hosts"]), str(x["version"])) for x in found]
    text = table(rows) if found else "No secrets. Run hostbox secrets set to store one."
    show(args, {"secrets": found}, text)


def rm(client: Client, args) -> int:
    if not confirmed(args, f"secret {args.name}"):
        print("Nothing was deleted.", file=sys.stderr)
        return 1
    show(args, client.delete_secret(args.name), f"{args.name} deleted")
    return 0
