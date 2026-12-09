import json
import sys

from hostbox.cli.commands import given
from hostbox.cli.guest import command, fresh, waking
from hostbox.cli.terminal import inert, write
from hostbox.client import jobs
from hostbox.client.client import Client
from hostbox.client.wake import woken

TIMED_OUT = 124
LOST = "hostbox: job {id} is lost: its machine stopped before the command ended"


def row(job: dict) -> str:
    return inert(f"{job['id']} {job['status']}")


def shown(args, job: dict) -> None:
    print(json.dumps(job, indent=2) if args.json else row(job))


def code_of(job: dict) -> int:
    status = job["status"]
    if status == "running":
        return TIMED_OUT
    if status == "lost":
        print(inert(LOST.format(**job)), file=sys.stderr)
        return 1
    return int(status.removeprefix("exited(").removesuffix(")"))


@waking
def start(client: Client, args) -> None:
    settings = given(cwd=args.cwd, envs=args.env and dict(args.env))
    shown(args, jobs.start(client, args.machine, command(args.command), **settings))


@waking
def ls(client: Client, args) -> None:
    found = jobs.listed(client, args.machine)
    if args.json:
        print(json.dumps(found, indent=2))
    else:
        for job in found["jobs"]:
            print(row(job))


def follow(client: Client, args) -> int:
    def show(text: str) -> None:
        if text and args.json:
            print(json.dumps({"log": text}), flush=True)
        elif text:
            write(args, sys.stdout, text)

    job = jobs.follow(client, args.machine, args.job, show)
    if args.json:
        print(json.dumps(job))
    return code_of(job)


@waking
def logs(client: Client, args) -> int | None:
    if args.follow:
        return follow(client, args)
    found = jobs.logs(client, args.machine, args.job)
    if args.json:
        print(json.dumps(found, indent=2))
    else:
        write(args, sys.stdout, found["log"])


def wait(client: Client, args) -> int:
    def once(seconds: float | None, ref: str) -> dict:
        return jobs.wait(client, ref, args.job, seconds)

    job = woken(client, args.machine, once, args.timeout, fresh)
    if "machineId" in job:
        said = f"hostbox: {args.machine} is still waking: {job['type']} {job['id']}"
        print(json.dumps(job, indent=2) if args.json else inert(said))
        return TIMED_OUT
    shown(args, job)
    return code_of(job)


@waking
def kill(client: Client, args) -> None:
    shown(args, jobs.kill(client, args.machine, args.job, args.signal))
