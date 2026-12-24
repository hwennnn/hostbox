import json
import sys
from argparse import Namespace
from time import sleep

from hostbox.cli.commands import given, piped_text, settled, show, table
from hostbox.cli.terminal import inert, write
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.wake import woken

RUN_MARGIN_SECONDS = 300
FOLLOW_SECONDS = 1
CANNOT_RUN = 125
MIB = 2**20
NO_SAMPLES = "no samples: a running machine gets one every 30 seconds"
CUT = "hostbox: output was cut at 1 MiB a stream; --stream gets all of it"
NOT_TEXT = "stdin must be UTF-8 text; hostbox push MACHINE FILE sends a file as it is"
NO_PROCESS_LOG = (
    "hostbox: these are hostbox's own steps for {}, not a program's output: hostbox "
    "jobs start runs a program and keeps its output, and jobs logs shows it"
)
WOKE = {"start": "was stopped; started it", "resume": "was suspended; resumed it"}


def wake(client: Client, machine: str, call, seconds=None):
    """Before the retry, prefer the lost-memory warning over the usual wake notice."""
    notices, wake_info = [], {}

    def attempt(left, ref):
        if wake_info:
            usual = f"{machine} {WOKE[wake_info['type']]}"
            message = notices[0] if notices else usual
            print(inert(f"hostbox: {message}"), file=sys.stderr)
        return call(left, ref)

    return woken(client, machine, attempt, seconds, notices.append, wake_info.update)


def waking(run):
    """Wake a stopped or suspended machine that refuses the command, and run it once
    more. The CLI waits for the wake as long as hostbox start does."""

    def once(client: Client, args) -> int | None:
        return wake(client, args.machine,
                    lambda _, ref: run(client, on(args, ref)))  # fmt: skip

    return once


def on(args, machine: str):
    """args naming the machine by the id a wake read it as."""
    return Namespace(**vars(args) | {"machine": machine})


def command(words: list[str]) -> dict:
    return {"cmd": words[0]} if len(words) == 1 else {"argv": words}


def exec_body(args) -> dict:
    return command(args.command) | given(
        cwd=args.cwd, envs=args.env and dict(args.env), timeoutSeconds=args.timeout,
        stdin=piped_text(NOT_TEXT) if args.stdin else None,
    )  # fmt: skip


def shown(args, result: dict) -> int:
    if args.json:
        print(json.dumps(result, indent=2))
        return result["exitCode"]
    write(args, sys.stdout, result["stdout"])
    write(args, sys.stderr, result["stderr"])
    if result["truncated"]:
        print(CUT, file=sys.stderr)
    return result["exitCode"]


def seen(name: str, text: str) -> bool:
    """Whether guest text is the last a person sees before hostbox's next line."""
    return bool(text) and (name == "stderr" or sys.stdout.isatty())


def refusal(args, said: dict, last: str) -> None:
    if said.get("exitCode") and said.get("egressRefused") and not args.json:
        # Only here: it imports the proxy's module, which an exec needs no other time.
        from hostbox.client.refusal import refused_line

        line = refused_line(args.machine, said["egressRefused"], person=True)
        gap = "\n" if last and not last.endswith("\n") else ""
        print(gap + inert(line), file=sys.stderr)


def streamed(client: Client, args, body: dict) -> int:
    last = ""
    for name, data in client.exec_events(args.machine, body):
        if args.json:
            print(json.dumps({"event": name} | data), flush=True)
        elif name != "exit":
            write(args, sys.stdout if name == "stdout" else sys.stderr, data["data"])
            last = data["data"] if seen(name, data["data"]) else last
        if name == "exit":
            refusal(args, data, last)
            return data["exitCode"]
    said = "the stream ended before the command did; it may have run"
    raise HostboxError(made_here("host_unavailable", said, False))


def exec_(client: Client, args) -> int:
    body = exec_body(args)

    def once(_, ref: str) -> int:
        if args.stream:
            return streamed(client, on(args, ref), body)
        result = client.exec(ref, body)
        code = shown(args, result)
        out, err = (result[name] for name in ("stdout", "stderr"))
        shown_last = err or (out if seen("stdout", out) else "")
        last = "\n" if result["truncated"] else shown_last
        refusal(args, result, last)
        return code

    try:
        return wake(client, args.machine, once)
    except KeyboardInterrupt:
        print("hostbox: interrupted; the command is killed", file=sys.stderr)
        return 1


def run_body(args) -> dict:
    deadline = None if args.keep else args.timeout + RUN_MARGIN_SECONDS
    return given(
        templateId=args.template, snapshotId=args.snapshot,
        deleteAfterSeconds=deadline,
    )  # fmt: skip


def cleaned(client: Client, args, machine: dict) -> bool:
    if args.keep:
        print(inert(f"hostbox: kept {machine['name']}"), file=sys.stderr)
        return True
    try:
        client.settle(client.delete(machine["id"], confirm=machine["id"]))
    except HostboxError as error:
        said = f"hostbox: {machine['name']} is still there: {error.message}"
        print(inert(said), file=sys.stderr)
        return False
    return True


def run(client: Client, args) -> int:
    try:
        machine = settled(client, client.create(run_body(args)))
    except HostboxError as error:
        from hostbox.cli import hints  # only here, since an exec needs it no other time

        said = f"hostbox: {hints.reworded(error.message, args)} ({error.code})"
        print(inert(said) + hints.lines(error, args, args.typed), file=sys.stderr)
        return CANNOT_RUN
    body = command(args.command) | {"timeoutSeconds": args.timeout}
    try:
        code = shown(args, client.exec(machine["id"], body))
    except BaseException:
        cleaned(client, args, machine)
        raise
    return code if cleaned(client, args, machine) else CANNOT_RUN


def line(operation: dict) -> str:
    said = (operation["error"] or {}).get("message", "")
    fields = ("createdAt", "type", "state", "id")
    return inert(" ".join(filter(None, (*map(operation.get, fields), said))))


def sample_line(sample: dict) -> str:
    used = sample["diskUsedBytes"]
    disk = "unknown" if used is None else f"{used // MIB} MiB"
    return (
        f"{sample['at']}  {sample['memBytes'] // MIB} of "
        f"{sample['memLimitBytes'] // MIB} MiB  {sample['cpuSeconds']:.1f} CPU seconds"
        f"  {sample['pids']} processes  disk {disk}"
    )


def metrics(client: Client, args) -> None:
    answer = client.machine_metrics(args.machine, args.since)
    lines = map(sample_line, answer["samples"])
    show(args, answer, "\n".join(lines) or NO_SAMPLES)


def egress(client: Client, args) -> None:
    answer = client.machine_egress(args.machine)
    rows = [
        (r["at"], r["host"], str(r["port"]), r["result"], str(r["bytesOut"]),
         str(r["bytesIn"])) for r in answer["connections"]
    ]  # fmt: skip
    head = ("AT", "HOST", "PORT", "RESULT", "OUT", "IN")
    empty = answer["reason"] or f"no connections since {answer['since']}"
    show(args, answer, table([head, *rows]) if rows else empty)


def logs(client: Client, args) -> None:
    print(inert(NO_PROCESS_LOG.format(args.machine)), file=sys.stderr)
    asked = {"machineId": client.machine(args.machine)["id"], "limit": args.tail}
    seen = set()
    while True:
        page = client.request("GET", "/v1/operations", params=asked)
        for operation in reversed(page["operations"]):
            mark = operation["id"], operation["state"]
            if mark not in seen:
                seen.add(mark)
                text = json.dumps(operation) if args.json else line(operation)
                print(text, flush=True)
        if not args.follow:
            return
        sleep(FOLLOW_SECONDS)
