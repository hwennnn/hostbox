import os
import re
import sys
from argparse import (
    SUPPRESS,
    ArgumentParser,
    ArgumentTypeError,
    BooleanOptionalAction,
    _SubParsersAction,
)
from contextlib import suppress
from importlib import import_module
from pathlib import Path

from hostbox.cli.terminal import inert

MAC = sys.platform == "darwin"
# Copies of bench.CHOICES and tunnel.HERE, whose modules import the client.
BENCH = (
    "create-exec start-exec exec resume raw fake burst ceilings compare table".split()
)
HERE = "."
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
UNTIL = "; for an ssh:// host, served here until Ctrl-C"


def later(where, *given):
    """What a command runs, from a module imported only once it runs, so --help
    and a usage error import no client."""
    if not isinstance(where, str):
        return where
    path, _, name = where.rpartition(".")
    module = path if path.startswith("hostbox.") else f"hostbox.cli.{path}"

    def run(*args):
        found = getattr(import_module(module), name)
        return (found(*given) if given else found)(*args)

    run.where = where
    return run


def duration(text: str) -> int:
    if found := re.fullmatch(r"(\d+)([smhd]?)", text):
        return int(found[1]) * UNITS[found[2]]
    raise ArgumentTypeError(f"{text!r} is not a duration; write it like 30m or 2h")


def positive(text: str) -> int:
    if re.fullmatch(r"\d+", text) and int(text) > 0:
        return int(text)
    raise ArgumentTypeError(f"{text!r} is not a whole number above 0")


def machine(text: str) -> str:
    if text.strip():
        return text
    raise ArgumentTypeError("an empty machine would narrow nothing")


def expiry(text: str) -> str:
    if text == "never" or re.fullmatch(r"\d+d", text):
        return text
    raise ArgumentTypeError(f"{text!r} is not an expiry; write it like 90d or never")


def pair(text: str) -> tuple[str, str]:
    key, equals, value = text.partition("=")
    if key and equals:
        return key, value
    raise ArgumentTypeError(f"{text!r} is not K=V")


def many(parser: ArgumentParser, flag: str, **options) -> None:
    parser.add_argument(flag, action="extend", nargs="+", **options)


def raw(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--raw", action="store_true", help="give a terminal the guest's bytes too"
    )


def add_settings(parser: ArgumentParser) -> None:
    parser.add_argument("--name", metavar="N", help="the machine's name")
    parser.add_argument(
        "--idle", choices=["stop", "suspend", "none"], help="what to do when idle"
    )
    parser.add_argument(
        "--idle-after", type=duration, metavar="D", help="idle time, such as 30m"
    )
    parser.add_argument(
        "--max-run", type=int, metavar="MIN", help="longest run in minutes, -1 for none"
    )
    parser.add_argument(
        "--start-on-boot", action=BooleanOptionalAction,
        help="start it again when a host reboot ends its run",
    )  # fmt: skip
    parser.add_argument(
        "--delete-after", type=duration, metavar="D", help="delete after this long"
    )
    many(parser, "--meta", type=pair, metavar="K=V", help="labels")


def add_create(add) -> None:
    parser = add("create", "commands.create", "make a machine and start it")
    parser.set_defaults(maker=True)
    add_settings(parser)
    parser.add_argument("--template", metavar="T", help="id or id@version")
    parser.add_argument(
        "--snapshot", metavar="S", help="start from this snapshot, on its template "
        "unless --template names another",
    )  # fmt: skip
    parser.add_argument("--vcpus", type=int, metavar="N")
    parser.add_argument("--mem-mib", type=int, metavar="M")
    parser.add_argument("--disk-gib", type=int, metavar="G")
    parser.add_argument("--stopped", action="store_true", help="do not start it")
    parser.add_argument(
        "--interactive", dest="priority", action="store_const", const="interactive",
        help="go ahead of batch machines in the queue",
    )  # fmt: skip
    parser.add_argument("--egress", choices=["none", "allowlist"])
    many(parser, "--allow", metavar="HOST", help="a host the machine may reach")
    many(parser, "--secret", metavar="NAME", help="a secret to select")
    many(parser, "--env", type=pair, metavar="K=V", help="readable in the guest")
    parser.add_argument(
        "--fail-fast", action="store_true", help="refuse now if there is no room"
    )
    no_wait(parser)


def no_wait(parser: ArgumentParser) -> None:
    parser.add_argument(
        "--no-wait", action="store_true", help="print the operation and do not wait"
    )


def add_set(add) -> None:
    parser = add("set", "commands.set_", "change a machine's settings")
    parser.add_argument("machine", help="id or name")
    add_settings(parser)
    many(parser, "--allow", metavar="HOST", help="let the machine reach this host")
    many(parser, "--disallow", metavar="HOST", help="take this host off its list")
    for flag in ("interactive", "batch"):
        parser.add_argument(
            f"--{flag}", dest="priority", action="store_const", const=flag
        )


def released(verb: ArgumentParser, required: bool) -> None:
    verb.add_argument(
        "--from", dest="source", type=Path, required=required, metavar="RELEASE",
        help="a release tarball, with SHA256SUMS and SHA256SUMS.sig beside it",
    )  # fmt: skip
    verb.add_argument(
        "--sha256", metavar="HEX", help="the tarball's SHA-256, in place of a signature"
    )


def add_host(add, plain: ArgumentParser) -> None:
    said = "install, inspect, and publish hostbox on this Linux host"
    actions = add("host", None, said, here=True).add_subparsers(
        dest="action", required=True
    )

    def action(name: str, run, said: str) -> ArgumentParser:
        verb = actions.add_parser(name, parents=[plain], help=said, description=said)
        verb.set_defaults(run=later(run))
        return verb

    installs = "mac.install" if MAC else "host.install"
    setup = action("install", installs, "make this machine a host, or repair it")
    released(setup, required=True)
    setup.add_argument("--force", action="store_true", help="on an untested system")
    setup.add_argument("--adopt", action="store_true", help="take over found data")
    setup.add_argument("--resize", action="store_true", help="size the pool again")
    setup.add_argument(
        "--expose", action="store_true", help="run tailscale serve, tailnet only"
    )
    setup.add_argument("--runtime", choices=["docker", "firecracker"])
    setup.add_argument("--require-vm", action="store_true", help="never use Docker")
    setup.add_argument(
        "--dedicated", action="store_true",
        help="nothing else runs here: size the pool from all of the free disk",
    )  # fmt: skip
    setup.add_argument(
        "--pool-gib", type=positive, metavar="N", help="make the disk pool N GiB"
    )
    setup.add_argument(
        "--pool-mem-mib", type=positive, metavar="N",
        help="let machines use N MiB of memory in all",
    )  # fmt: skip
    setup.add_argument(
        "--dirty-limits", action=BooleanOptionalAction,
        help="set vm.dirty_bytes low for the whole host, or leave it as it is",
    )  # fmt: skip
    measure = "measure whether this kernel needs them, and keep them only if so"
    setup.add_argument("--measure-dirty-limits", action="store_true", help=measure)
    setup.add_argument("--yes", action="store_true", help="make the changes it lists")
    if not MAC:
        purges = "delete hostbox and its data, as host uninstall --purge does"
        setup.add_argument("--purge", action="store_true", help=purges)
        asks = "what --purge asks for"
        setup.add_argument("--confirm", metavar="HOSTNAME", help=asks)
    newer = action("upgrade", "host.upgrade", "move to a newer release, or back")
    released(newer, required=False)
    newer.add_argument(
        "--rollback", action="store_true", help="go back to the previous version"
    )
    newer.add_argument("--yes", action="store_true", help="roll back without asking")
    leaves = "mac.uninstall" if MAC else "host.uninstall"
    leave = action("uninstall", leaves, "remove hostbox and keep the data")
    leave.add_argument("--purge", action="store_true", help="delete the data too")
    leave.add_argument(
        "--confirm", metavar="HOSTNAME", help="what --purge asks for, off a terminal"
    )
    action("resize", "host.resize", "size the pool again").add_argument(
        "--yes", action="store_true", help="do not ask first"
    )
    status = later("host.status")
    shows = later("mac.inside", ("host", "status"), status) if MAC else status
    action("status", shows, "show the version, the pool, and the wall")
    said = "say which runtime made the machines of a database that names none"
    def made_by(client, args) -> int:
        verb, here = ("host", "made-by", args.runtime), later("host.made_by")
        return later("mac.inside", verb, here)(client, args) if MAC else here(
            client, args
        )

    action("made-by", made_by, said).add_argument(
        "runtime", choices=["docker", "fake", "firecracker"]
    )
    said = "publish hostboxd inside your tailnet with tailscale serve"
    action("expose", "expose.run", said)


def add_template(add) -> None:
    said = "build a template's image, or export it as a root filesystem"
    actions = add("template", "template.run", said, here=True).add_subparsers(
        dest="action", required=True
    )
    shown = actions.add_parser("ls", help="each version, its size, and what names it")
    json = {"action": "store_true", "default": SUPPRESS, "help": "print JSON"}
    shown.add_argument("--json", **json)
    image = actions.add_parser("build", help="build the image")
    image.add_argument("template", help="the template's id")
    mine = "your own, in place of hostbox's: FROM $HOSTBOX_BASE, after ARG "
    mine += "HOSTBOX_BASE=hostbox-template-base, builds on this release's base"
    image.add_argument("--dockerfile", type=Path, metavar="PATH", help=mine)
    fetch = actions.add_parser("install", help="add a template from the release")
    fetch.add_argument("template", help="the template's id")
    export = actions.add_parser("export", help="write an ext4 file with the agent in")
    export.add_argument("template", help="the template's id")
    file = {"type": Path, "required": True, "metavar": "FILE"}
    export.add_argument("--agent", help="the hostbox-agent binary", **file)
    export.add_argument("-o", dest="output", help="the ext4 file", **file)


def add_guest(add) -> None:
    command = {"nargs": "+", "metavar": "CMD", "help": "one shell string, or an argv"}
    run = add("exec", "guest.exec_", "run a command in a machine")
    run.add_argument("machine", help="id or name")
    run.add_argument("--cwd", metavar="D", help="an absolute directory")
    many(run, "--env", type=pair, metavar="K=V", help="for this command only")
    run.add_argument("--timeout", type=duration, metavar="S", help="such as 60s")
    run.add_argument("--stdin", action="store_true", help="pass our stdin on")
    run.add_argument("--stream", action="store_true", help="print output as it comes")
    raw(run)
    run.add_argument("command", **command)
    said = "create a machine, run a command, delete the machine"
    once = add("run", "guest.run", said)
    once.set_defaults(maker=True)
    source = once.add_mutually_exclusive_group()
    source.add_argument("--template", metavar="T", help="id or id@version")
    source.add_argument("--snapshot", metavar="S", help="start from this snapshot")
    once.add_argument(
        "--timeout", type=duration, default=60, metavar="D", help="such as 60s"
    )
    once.add_argument("--keep", action="store_true", help="do not delete the machine")
    raw(once)
    once.add_argument("command", **command)
    seen = add("metrics", "guest.metrics", "show a machine's memory, CPU, and disk")
    seen.add_argument("machine", help="id or name")
    seen.add_argument("--since", default="1h", metavar="D", help="at most 24h")
    read = add("logs", "guest.logs", "show a machine's last operations")
    read.add_argument("machine", help="id or name")
    read.add_argument("--tail", type=int, default=20, metavar="N", help="how many")
    read.add_argument("-f", "--follow", action="store_true", help="keep printing")


def add_egress(add) -> None:
    seen = add("egress", "guest.egress", "show a machine's last connections out")
    seen.add_argument("machine", help="id or name")


def add_files(add) -> None:
    listing = add("files", "files.ls", "list a directory or show a text file")
    listing.add_argument("machine", help="id or name")
    listing.add_argument("path", nargs="?", metavar="PATH", help="default /data/home")
    raw(listing)
    send = add("push", "files.push", "copy a file into a machine")
    send.add_argument("machine", help="id or name")
    send.add_argument("local", metavar="LOCAL", help="a file here")
    send.add_argument("remote", nargs="?", metavar="REMOTE", help="default in home")
    fetch = add("pull", "files.pull", "copy a file out of a machine")
    fetch.add_argument("machine", help="id or name")
    fetch.add_argument("remote", metavar="REMOTE", help="an absolute path")
    fetch.add_argument("local", nargs="?", metavar="LOCAL", help="default its name")


def group(verbs, common: ArgumentParser, name: str, said: str, **defaults):
    parent = verbs.add_parser(name, help=said, description=said)
    parent.set_defaults(here=False, **defaults)
    verbs = parent.add_subparsers(dest=name, required=True, metavar="COMMAND")

    def verb(name: str, run, said: str, flags=common) -> ArgumentParser:
        parser = verbs.add_parser(name, parents=[flags], help=said, description=said)
        parser.set_defaults(run=later(run), parser=parser)
        return parser

    return verb


def add_snapshot(add, verbs, common: ArgumentParser) -> None:
    verb = group(verbs, common, "snapshot", "save, list, or delete copies of a disk")
    save = verb("save", "commands.snapshot_save", "copy a stopped machine's disk")
    save.set_defaults(maker=True)
    save.add_argument("machine", help="id or name")
    save.add_argument("--name", required=True, metavar="N", help="what to call it")
    verb("ls", "commands.snapshot_ls", "list snapshots")
    remove = verb("rm", "commands.snapshot_rm", "delete a snapshot for good")
    remove.add_argument("snapshot", help="id or name")
    remove.add_argument("--yes", action="store_true", help="do not ask first")
    said = "copy a stopped machine: snapshot, create from it, delete the snapshot"
    fork = add("fork", "commands.fork", said)
    fork.set_defaults(maker=True)
    fork.add_argument("machine", help="id or name")
    fork.add_argument("--name", required=True, metavar="N", help="the new machine")


def add_jobs(verbs, common: ArgumentParser) -> None:
    verb = group(verbs, common, "jobs", "run commands that outlive the connection")
    start = verb("start", "jobs.start", "start a command and answer at once")
    start.add_argument("machine", help="id or name")
    start.add_argument("--cwd", metavar="D", help="an absolute directory")
    many(start, "--env", type=pair, metavar="K=V", help="for this command only")
    start.add_argument(
        "command", nargs="+", metavar="CMD", help="one shell string, or an argv"
    )
    verb("ls", "jobs.ls", "list a machine's jobs").add_argument(
        "machine", help="id or name"
    )
    read = verb("logs", "jobs.logs", "show the last 200 lines of a job's log")
    wait = verb("wait", "jobs.wait", "wait for a job, holding a lease")
    kill = verb("kill", "jobs.kill", "signal a job's process group")
    for parser in (read, wait, kill):
        parser.add_argument("machine", help="id or name")
        parser.add_argument("job", help="its id")
    read.add_argument(
        "-f", "--follow", action="store_true",
        help="the whole log, then keep printing, holding a lease",
    )  # fmt: skip
    raw(read)
    wait.add_argument("--timeout", type=duration, metavar="D", help="such as 10m")
    kill.add_argument("--signal", default="TERM", metavar="SIG", help="such as KILL")


def add_desktop(verbs, common: ArgumentParser) -> None:
    verb = group(verbs, common, "desktop", "start, stop, or look at a machine's screen")
    for name, said in (
        ("start", "start the screen"), ("stop", "end the screen and its programs"),
        ("status", "say whether the screen runs"),
        ("handback", "give the controls back to the agent from this session"),
        ("open", "watch the screen in a browser, view only" + UNTIL),
        ("screenshot", "save the screen as a PNG"),
    ):  # fmt: skip
        runs = {"screenshot": "desktop.screenshot", "open": "desktop.open_screen"}
        parser = verb(name, runs.get(name) or later("desktop.action", name), said)
        parser.add_argument("machine", help="id or name")
        if name == "open":
            said = "and take control from the page at once"
            parser.add_argument("--control", action="store_true", help=said)
    parser.add_argument("-o", dest="output", metavar="FILE", help="default MACHINE.png")


def add_admin(verbs, common: ArgumentParser) -> None:
    verb = group(verbs, common, "admin", "reap, reconcile, or drain this host")
    verb("reap", "commands.reap", "apply the idle, run, and delete rules now")
    drain = verb("drain", "commands.drain", "stop every machine, refuse new starts")
    drain.add_argument("--resume", action="store_true", help="end the drain")
    said = "list orphans; with --yes, remove the kinds named"
    sweep = verb("gc", "commands.gc", said)
    for flag, said in (
        ("--disks", "remove orphan disks"), ("--snapshots", "remove orphan snapshots"),
        ("--templates", "remove template versions nothing names, but the newest"),
        ("--yes", "remove them for good"),
    ):  # fmt: skip
        sweep.add_argument(flag, action="store_true", help=said)


def add_tokens(verbs, common: ArgumentParser) -> None:
    said = "let an agent client in, or end its access"
    verb = group(verbs, common, "token", said, credential="quiet")
    create = verb("create", "tokens.create", "make an agent token; prints it once")
    create.add_argument("name", help="what to call the client")
    scope = create.add_mutually_exclusive_group()
    scope.add_argument("--machine", type=machine, metavar="M", help="only this machine")
    scope.add_argument(
        "--all", dest="scope", action="store_const", const="all",
        help="every tool on every machine; needs an expiry",
    )  # fmt: skip
    scope.add_argument(
        "--owner", dest="scope", action="store_const", const="owner",
        help="every route but /mcp, for the owner's own computer; needs an expiry",
    )  # fmt: skip
    create.add_argument("--max-machines", type=positive, metavar="N", help="for own")
    create.add_argument(
        "--expires", type=expiry, default="90d", metavar="90d|never", help="1 to 365d"
    )
    shown = verb("ls", "tokens.ls", "agent tokens: scope, last used, expiry, machines")
    by = "only those this owner credential made"
    shown.add_argument("--made-by", metavar="NAME", help=by)
    end = verb("revoke", "tokens.revoke", "end a token now")
    end.add_argument("name", nargs="?", help="id or name")
    end.add_argument("--stop", action="store_true", help="also stop its machines")
    end.add_argument("--made-by", metavar="NAME", help=f"every live one, {by}")
    end.add_argument("--yes", action="store_true", help="with --made-by, do not ask")
    said = "on the host: a new owner token; agent tokens still work"
    verb("rotate-owner", "tokens.rotate_owner", said).set_defaults(here=True)


def add_secrets(verbs, common: ArgumentParser, plain: ArgumentParser) -> None:
    said = "store credentials the egress proxy sends"
    verb = group(verbs, common, "secrets", said, credential="quiet")
    said = "store a value from stdin or a hidden prompt; HOSTBOX_HOST picks the host"
    put = verb("set", "secrets.put", said, plain)
    # The client of a host saved by ssh:// or lima sends this, so the command
    # there goes to that host's own hostboxd and to no host saved on it.
    put.add_argument("--on", dest="host", choices=[HERE], help=SUPPRESS)
    put.add_argument("name", help="what machines select it by")
    many(put, "--host", dest="hosts", required=True, metavar="HOST", help="exact")
    put.add_argument("--header", metavar="H", help="default Authorization")
    put.add_argument("--format", metavar="F", help="default 'Bearer {value}'")
    verb("ls", "secrets.ls", "names, hosts, and versions, never a value")
    remove = verb("rm", "secrets.rm", "delete a secret for good")
    remove.add_argument("name", help="its name")
    remove.add_argument("--yes", action="store_true", help="do not ask first")


def add_bench(add) -> None:
    parser = add("bench", "bench.run", "measure this host; see docs/perf")
    parser.set_defaults(maker=True)
    parser.add_argument("scenario", choices=BENCH)
    parser.add_argument(
        "--runs", type=positive, default=5, metavar="N", help="at least 5"
    )
    parser.add_argument(
        "--samples", type=positive, default=20, metavar="N", help="a side in a run"
    )
    parser.add_argument(
        "--runtime", choices=["docker", "fake"],
        help="start a hostboxd of its own on this runtime; "
        "without it, drive HOSTBOX_URL",
    )  # fmt: skip
    parser.add_argument("--out", type=Path, metavar="FILE", help="add each run here")
    parser.add_argument(
        "--template", metavar="T", help="pin one on an engine others build on"
    )
    parser.add_argument(
        "--config",
        type=Path,
        metavar="FILE",
        help="config.toml for bench's own hostboxd",
    )
    parser.add_argument("--base", type=Path, metavar="DIR", help="compare: a checkout")
    parser.add_argument(
        "--rounds", type=positive, default=10, metavar="N", help="compare: a side"
    )


def said_version(record: Path) -> str | None:
    """The version a record of hostbox's own names: not hostbox-sdk's or another's."""
    said = {}
    with open(record / "METADATA", encoding="utf-8") as lines:
        for line in lines:
            if not line.strip():  # the headers end at the first blank line
                break
            name, _, value = line.partition(": ")
            said.setdefault(name, value.strip())
    return said.get("Version") if said.get("Name", "").lower() == "hostbox" else None


class Unbuilt:
    """A command's parser that is only named: what it is given goes nowhere."""

    def __init__(self, **_) -> None:
        pass

    def __getattr__(self, _):
        return lambda *_, **__: self


class Verbs(_SubParsersAction):
    """Builds the parser of the command named alone, 7 ms for them all; the rest
    are named, for --help and the list of choices."""

    named: str | None = None

    def add_parser(self, name, **kwargs):
        if self.named in (None, name):
            return super().add_parser(name, **kwargs)
        kept, self._parser_class = self._parser_class, Unbuilt
        try:
            return super().add_parser(name, **kwargs)
        finally:
            self._parser_class = kept


class Parser(ArgumentParser):
    @property
    def version(self) -> str:
        """Read for --version alone, from the first record of hostbox on the path,
        as importlib.metadata finds it, which takes 10 ms to import and look."""
        for folder in sys.path:
            with suppress(OSError):
                for name in os.listdir(folder or "."):
                    if name.startswith("hostbox-") and name.endswith(".dist-info"):
                        if said := said_version(Path(folder, name)):
                            return f"hostbox {said}"
        from importlib.metadata import version

        return f"hostbox {version('hostbox')}"

    def error(self, message: str):
        super().error(inert(message))


def build(argv: list[str] | None = None) -> ArgumentParser:
    """Every command's parser, or with argv only the one it names: the parser
    takes no option with a value, so its first word not an option is that."""
    parser = Parser(prog="hostbox", description="Computers for agents.")
    parser.add_argument("--version", action="version")
    verbs = parser.add_subparsers(
        dest="command", required=True, metavar="COMMAND", action=Verbs
    )
    if argv is not None:
        verbs.named = next((w for w in argv if not w.startswith("-")), "")
    plain = ArgumentParser(add_help=False)
    plain.add_argument("--json", action="store_true", help="print JSON")
    common = ArgumentParser(add_help=False, parents=[plain])
    common.add_argument(
        "--host", metavar="NAME", help="use a host that hostbox connect saved"
    )

    def add(name: str, run, said: str, here: bool = False) -> ArgumentParser:
        flags = plain if here else common
        verb = verbs.add_parser(name, parents=[flags], help=said, description=said)
        verb.set_defaults(run=later(run), parser=verb, here=here)
        return verb

    start = add("up", "mac.up" if MAC else "service.up", "start hostboxd", here=True)
    start.add_argument(
        "--runtime", choices=["docker", "fake", "firecracker"],
        help="the runtime for this host; without it, the config's",
    )  # fmt: skip
    start.add_argument("--detach", action="store_true", help="run in the background")
    said = "stop every machine, then hostboxd"
    stop = add("down", "mac.down" if MAC else "service.down", said, here=True)
    said = "leave the machines as they are"
    stop.add_argument("--keep", action="store_true", help=said)
    for verb, does in ((start, "and at every login"), (stop, "and not at login")):
        verb.add_argument("--at-login", action="store_true", help=f"a Mac: {does}")
    said = "pair with a host and save it"
    target, named = later("connect.target"), later("connect.host_name")
    joining = add("connect", "connect.connect", said, here=True)
    joining.add_argument(
        "target", type=target, nargs="?",
        help="ssh://USER@ADDR, https://NAME, or local; none to change only clients",
    )  # fmt: skip
    picks = later("clients.named")
    joining.add_argument(
        "--add-to", type=picks, nargs="?", const=[], metavar="CLIENTS",
        help="add hostbox mcp to these MCP clients, by commas: claude-code, codex, "
        "cursor, vscode, claude-desktop; with none, pick from those found",
    )  # fmt: skip
    joining.add_argument(
        "--remove-from", type=picks, metavar="CLIENTS", help="take it out of these"
    )
    for flag, said in (
        ("--replace", "replace another server of that name"),
        ("--dry-run", "print each entry and command a change would make; make none"),
        ("--check", "say which host each client's hostbox runs for, and if it answers"),
    ):
        joining.add_argument(flag, action="store_true", help=said)
    joining.add_argument(
        "--pair", metavar="CODE", help="a pairing code; leave it out to be asked"
    )
    joining.add_argument(
        "--name", type=named, metavar="N", help="what to call this host"
    )
    joining.add_argument(
        "--machine", type=machine, metavar="M",
        help="save a token that reaches only this machine",
    )
    joining.add_argument(
        "--owner", action="store_true",
        help="one sudo now on an ssh:// host, and always on a Mac's local: then "
        "every command but hostbox mcp acts as the owner",
    )
    add_host(add, plain)
    saved = group(verbs, plain, "hosts", "the hosts connect saved; * is the default")
    saved("ls", "connect.hosts", "each saved host").set_defaults(here=True)
    picked = saved("use", "connect.use", "make a saved host the default")
    picked.set_defaults(here=True)
    picked.add_argument("name", type=named, help="a saved host")
    said = "forget a saved host here, and revoke its owner credential"
    dropped = saved("rm", "connect.forget", said)
    dropped.set_defaults(here=True)
    dropped.add_argument("name", type=named, help="a saved host")
    dropped.add_argument(
        "--force", action="store_true", help="forget it here though the revoke failed"
    )
    add("pair", "connect.pair", "print a one-use pairing code for a new client")
    said = "open the dashboard in a browser, signed in" + UNTIL
    add("open", "connect.open_page", said)
    said = "probe this host and say what would stop an install"
    checks = later("doctor.run")
    checks = later("mac.inside", ("doctor",), checks) if MAC else checks
    add("doctor", checks, said, here=True).add_argument(
        "--isolation", action="store_true",
        help="run the contained attacks on this install, with machines of its own",
    )  # fmt: skip
    said = "show the host, the pool, and whether hostboxd is up"
    add("status", "service.status", said)
    add("pool", "service.pool", "show slots, the queue, and machine counts")
    trail = add("audit", "audit.show", "list what tokens did, oldest first")
    trail.add_argument("--token", metavar="NAME|ID", help="only this token's")
    trail.add_argument(
        "--since", type=duration, default=86400, metavar="D", help="default 1d"
    )
    trail.add_argument("--until", type=duration, metavar="D", help="this long ago")
    add_template(add)
    add_create(add)
    listing = add("ls", "commands.ls", "list machines")
    many(listing, "--meta", type=pair, metavar="K=V", help="only these labels")
    listing.add_argument("--state", metavar="S", help="only this state")
    add("get", "commands.get", "show one machine").add_argument(
        "machine", help="id or name"
    )
    for name, said in (
        ("start", "start a stopped machine"),
        ("stop", "stop a machine; the disk stays and the processes end"),
        ("suspend", "save a machine's memory and free its slot"),
        ("resume", "bring a suspended machine back"),
    ):
        verb = add(name, later("commands.action", name), said)
        verb.add_argument("machine", help="id or name")
        no_wait(verb)
    remove = add("rm", "commands.rm", "delete machines and their disks for good")
    remove.add_argument("machine", nargs="+", help="id or name; several delete several")
    remove.add_argument("--yes", action="store_true", help="do not ask first")
    add_set(add)
    add_guest(add)
    add_egress(add)
    add_files(add)
    forward = add("port", "port.run", "serve a guest's port on this computer")
    forward.add_argument("machine", help="id or name")
    forward.add_argument("port", type=later("port.number"), help="the guest's port")
    forward.add_argument("--listen", type=later("port.listen"), metavar="HOST:PORT",
                         help="default 127.0.0.1 and the same port")  # fmt: skip
    add_snapshot(add, verbs, common)
    add_jobs(verbs, common)
    add_admin(verbs, common)
    add_desktop(verbs, common)
    add_tokens(verbs, common)
    add_secrets(verbs, common, plain)
    add_bench(add)
    said = "serve every control as an MCP tool on stdio"
    server = add("mcp", "hostbox.mcp.server.run", said)
    server.set_defaults(agent=True)
    reach = server.add_mutually_exclusive_group()
    reach.add_argument(
        "--machine", type=machine, metavar="NAME",
        help="offer only this machine's tools",
    )
    reach.add_argument(
        "--admin", action="store_true",
        help="offer the host-wide tools, and deleting any machine",
    )  # fmt: skip
    return parser
