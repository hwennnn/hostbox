"""What a refusal tells the person who typed the command: the flag they typed, where
the API names its own field, and the command to run next. The API's words, and an MCP
tool's own `next`, stay as they are."""

import os
import re
import shlex

from hostbox.cli.terminal import inert
from hostbox.client.hosts import NAME, plain_loopback
from hostbox.dirs import INSTALL

FLAGS = {
    "name": "--name", "vcpus": "--vcpus", "memMiB": "--mem-mib",
    "persistentDiskGiB": "--disk-gib", "templateId": "--template",
    "snapshotId": "--snapshot", "idleAfterSeconds": "--idle-after",
    "maxRunMinutes": "--max-run", "deleteAfterSeconds": "--delete-after",
    "egress.hosts": "--allow", "secrets": "--secret", "metadata": "--meta",
    "env": "--env", "envs": "--env", "cwd": "--cwd", "timeoutSeconds": "--timeout",
}  # fmt: skip
SHAPES = {
    "--name": "lowercase letters, digits, and dashes, 63 at most, such as my-app",
    "--allow": "a host name alone, in lowercase, such as pypi.org",
    "--env": "a name of letters, digits, and _, such as API_URL=VALUE",
    "--meta": "a name of letters, digits, _, ., and -, such as team=web",
}
FIELD = re.compile(
    "({})((?:\\.[^:]*)?)(: | is )".format("|".join(sorted(map(re.escape, FLAGS))))
)
PATTERN = re.compile(r"String should match pattern '.*'$")
LISTS = (
    ("no machine ", "ls", "lists the machines"),
    ("no snapshot ", "snapshot ls", "lists the snapshots"),
    ("no template ", "template ls", "lists the templates"),
    ("no secret ", "secrets ls", "lists the secrets"),
    ("no token ", "token ls", "lists the tokens"),
    ("no job ", "jobs ls {machine}", "lists its jobs"),
    ("no file ", "files {machine} DIR", "lists a folder there"),
)
STATUS = "sudo hostbox host status says why, and the command that starts it"


def reworded(message: str, args) -> str:
    """The message about the flag that was typed. A field of a command without that
    flag, such as the name `token create` takes, stays as the API says it."""
    if not (found := FIELD.match(message)):
        return message
    field, more, sep = found.groups()
    flag, said = FLAGS[field], message[found.end() :]
    said = said.replace("Input should be", "must be")
    if flag not in getattr(args.parser, "_option_string_actions", {}):
        shape = PATTERN.match(said) and SHAPES.get(flag)
        return f"{field}: must be {shape}" if shape else message
    typed = [*(getattr(args, "allow", None) or ())] if flag == "--allow" else []
    at = more.removeprefix(".")
    # set sends the hosts the machine had before the ones typed, so only create's count.
    if args.command == "create" and at.isdecimal() and int(at) < len(typed):
        flag = f"{flag} {typed[int(at)]}"
    elif at and flag != "--allow":
        flag = f"{flag} {at.removesuffix('.[key]')}"
    if PATTERN.match(said):
        return f"{flag}: must be {SHAPES.get(flag.split()[0], 'of another shape')}"
    return f"{flag}{sep}{said}"


def targeted(args, verb: str, machine: str) -> str | None:
    """Preserve one-shot selectors without printing a private URL or token."""
    name = getattr(args, "chosen", None) or getattr(args, "host", None)
    name = name or os.environ.get("HOSTBOX_HOST")
    url = os.environ.get("HOSTBOX_URL", "")
    if machine.startswith("-") or inert(machine) != machine:
        return None
    words = ["hostbox", verb, machine]
    if name and name != ".":
        if not NAME.fullmatch(name):
            return None
        return shlex.join([*words, "--host", name])
    if name == ".":
        words.append("--host=.")
    if url:
        if not plain_loopback(url):
            return None
        return f"HOSTBOX_URL={shlex.quote(url)} {shlex.join(words)}"
    if os.environ.get("HOSTBOX_TOKEN"):
        return None
    return shlex.join(words)


def following(error, args, typed: str) -> str | None:
    """The command to run next, or None where the message already says it, or nothing
    this side knows helps. `typed` is this command as the host's owner runs it."""
    code, said = error.code, error.message
    named = getattr(args, "chosen", None) or getattr(args, "host", None)
    overridden = any(os.environ.get(f"HOSTBOX_{k}") for k in ("HOST", "URL", "TOKEN"))
    here = bool(typed) and not named and not overridden and INSTALL.config.is_dir()
    where = f" --host {shlex.quote(named)}" if named and NAME.fullmatch(named) else ""
    if code == "not_found":
        for start, verb, does in LISTS:
            if said.startswith(start):
                verb = verb.format(machine=getattr(args, "machine", "MACHINE"))
                return f"hostbox {verb}{where} {does}"
    elif code == "name_taken":
        verb = {"snapshot": "snapshot ls", "token": "token ls"}.get(args.command, "ls")
        return f"pick another name; hostbox {verb}{where} lists those in use"
    elif code == "invalid_key" and "hostbox connect" not in said:
        if os.environ.get("HOSTBOX_TOKEN"):
            return "unset HOSTBOX_TOKEN to use the token saved here, or set a new one"
        again = "hostbox connect, with this host's address, saves a new token"
        return f"{again}, and sudo hostbox acts as the owner" if here else again
    elif code == "permission_denied" and "a token of scope" in said:
        if "; " in said:
            return None
        if not here:
            return "ask the owner of the selected host to run this command"
        return f"{typed} runs this as the host's owner"
    elif code == "quota_exceeded" and "machine limit" in said:
        owner = "ask the host owner for more room"
        if here:
            owner = f"{typed} is not held to it"
        remove = targeted(args, "rm", "MACHINE")
        if not remove:
            return "check the selected host, or ask the host owner for more room"
        return f"{remove} removes one, or {owner}"
    elif code == "unsupported_on_runtime" and args.command == "suspend":
        stop = targeted(args, "stop", args.machine)
        if not stop:
            return "check the selected host before stopping the machine"
        return f"{stop} frees its memory and keeps /data; what runs in it ends"
    elif code == "host_unavailable" and said.startswith("cannot reach hostboxd at"):
        if "virtual machine" in said:
            return None
        if here:
            return STATUS
        return "check the selected host and its address with hostbox hosts ls"
    return None


def lines(error, args, typed: str) -> str:
    after = following(error, args, typed)
    return f"\nnext: {inert(after)}" if after else ""
