import sys
from getpass import getpass

from hostbox.cli.commands import confirmed, given, piped_text, show, table
from hostbox.cli.tokens import on_the_host, picked
from hostbox.client.client import Client


def value() -> str:
    if sys.stdin.isatty():
        return getpass("Value (not shown): ")
    said = piped_text("a secret's value must be UTF-8 text")
    return said.removesuffix("\n").removesuffix("\r")


def put(client: Client, args) -> None:
    body = {"value": value(), "hosts": args.hosts}
    more = given(header=args.header, format=args.format)
    flags = [f"--{k}={v}" for k, v in more.items()]
    flags += [word for each in args.hosts for word in ("--host", each)]
    sent = (flags, args.name, "secrets", body["value"])
    there = on_the_host(picked(args), "set", *sent, client=client)
    made = there or client.put_secret(args.name, body | more)
    show(args, made, f"{made['name']} stored, version {made['version']}")


def ls(client: Client, args) -> None:
    there = on_the_host(picked(args), "ls", group="secrets", client=client)
    found = [
        {"name": x["name"], "hosts": x["hosts"], "version": x["version"]}
        for x in (there["secrets"] if there else client.secrets())
    ]
    rows = [("NAME", "HOSTS", "VERSION")]
    rows += [(x["name"], ",".join(x["hosts"]), str(x["version"])) for x in found]
    text = table(rows) if found else "No secrets. Run hostbox secrets set to store one."
    show(args, {"secrets": found}, text)


def rm(client: Client, args) -> int:
    if not confirmed(args, f"secret {args.name}"):
        print("Nothing was deleted.", file=sys.stderr)
        return 1
    sent = (["--yes"], args.name, "secrets")
    there = on_the_host(picked(args), "rm", *sent, client=client)
    show(args, there or client.delete_secret(args.name), f"{args.name} deleted")
    return 0
