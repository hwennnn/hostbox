import json
import posixpath
import sys
from pathlib import Path
from uuid import uuid4

from hostbox.cli.guest import waking
from hostbox.cli.terminal import inert, write
from hostbox.client.client import Client

HOME = "/data/home"


def row(entry: dict) -> str:
    mark = "/" if entry["type"] == "dir" else ""
    fields = entry["mode"], f"{entry['size']:>12}", entry["modTime"]
    return inert(f"{' '.join(fields)} {entry['path']}{mark}")


def there(args, path: str | None) -> None:
    """A path in the machine has no folder to start from, so it is whole, unlike the
    one here beside it."""
    if path and not path.startswith("/"):
        args.parser.error(
            f"{path} is the machine's side, which starts with /, such as "
            f"{HOME}/{posixpath.basename(path) or 'out.txt'}"
        )


def ls(client: Client, args) -> None:
    there(args, args.path)
    found = client.files(args.machine, args.path)
    if args.json:
        print(json.dumps(found, indent=2))
    elif found["type"] == "dir":
        for entry in found["entries"]:
            print(row(entry))
    elif found["content"] is None:
        print(row(found))
        print("hostbox: not shown; hostbox pull gets the bytes", file=sys.stderr)
    else:
        write(args, sys.stdout, found["content"])


@waking
def pull(client: Client, args) -> None:
    there(args, args.remote)
    name = posixpath.basename(args.remote)
    if not name:
        args.parser.error(f"{args.remote} names no file")
    local = Path(args.local or name)
    local = local / name if local.is_dir() else local
    part = local.with_name(f".{local.name}.{uuid4().hex}.part")
    try:
        with (
            client.file_bytes(args.machine, args.remote) as chunks,
            part.open("wb") as out,
        ):
            for chunk in chunks:
                out.write(chunk)
        part.replace(local)
    finally:
        part.unlink(missing_ok=True)
    if args.json:
        print(json.dumps({"path": str(local), "size": local.stat().st_size}))


@waking
def push(client: Client, args) -> None:
    local = Path(args.local)
    if not local.is_file():
        args.parser.error(f"{local} is not a file")
    there(args, args.remote)
    remote = args.remote or f"{HOME}/{local.name}"
    mode = f"{local.stat().st_mode & 0o777:04o}"
    with local.open("rb") as body:
        made = client.write_file(args.machine, remote, body, mode=mode)
    if args.json:
        print(json.dumps(made))
