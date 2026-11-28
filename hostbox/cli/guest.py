import json
import sys
from time import sleep

from hostbox.cli.commands import given, piped_text, show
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
NO_PROCESS_LOG = "hostbox: process 1's output has no route yet; these are operations"


def fresh(said: str) -> None:
    print(f"hostbox: {said}", file=sys.stderr)


def waking(run):
    """Wake a stopped or suspended machine that refuses the command, and run it once
    more. The CLI waits for the wake as long as hostbox start does."""

    def woke(client: Client, args) -> int | None:
        return woken(client, args.machine, lambda _: run(client, args), None, fresh)

    return woke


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


def streamed(client: Client, args, body: dict) -> int:
    for name, data in client.exec_events(args.machine, body):
        if args.json:
            print(json.dumps({"event": name} | data), flush=True)
        elif name != "exit":
            write(args, sys.stdout if name == "stdout" else sys.stderr, data["data"])
        if name == "exit":
            return data["exitCode"]
    said = "the stream ended before the command did; it may have run"
    raise HostboxError(made_here("host_unavailable", said, False))


def exec_(client: Client, args) -> int:
    body = exec_body(args)

    def once(_) -> int:
        if args.stream:
            return streamed(client, args, body)
        return shown(args, client.exec(args.machine, body))

    try:
        return woken(client, args.machine, once, None, fresh)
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
        machine = client.settle(client.create(run_body(args)))
    except HostboxError as error:
        print(inert(f"hostbox: {error.message} ({error.code})"), file=sys.stderr)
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


def logs(client: Client, args) -> None:
    print(NO_PROCESS_LOG, file=sys.stderr)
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
