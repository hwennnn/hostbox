"""Define repeatable workloads for machine lifecycle and execution timings."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from time import perf_counter
from typing import Any
from uuid import uuid4

from hostbox.bench.report import Sample
from hostbox.bench.sides import Clock, WrongWork
from hostbox.client.client import HostboxError
from hostbox.runtime.base import DiskBusy, RuntimeUnavailable

FAILED = (HostboxError, RuntimeUnavailable, DiskBusy, WrongWork)
BURSTS = (1, 2, 4, 8, 16, 32)


def nonce() -> str:
    return uuid4().hex


def split(phases: dict, taken: list) -> dict[str, float] | None:
    """The sample's operation's steps, every attempt, and the rest of its accept and
    converge: a step can begin before the create's answer reaches the client.
    None is a split not to be trusted."""
    steps: dict[str, float] = {}
    try:
        for each in taken:
            steps[each["step"]] = round(steps.get(each["step"], 0) + each["ms"], 3)
        spans = phases["accept"] + phases["converge"]
        rest = round(spans - sum(steps.values()), 3) if steps else 0
    except (KeyError, TypeError):
        return None
    return None if rest < 0 else steps | ({"rest": rest} if steps else {})


def sample(side, work: Callable[[Clock], None]) -> Sample:
    clock = Clock()
    try:
        work(clock)
    except FAILED as why:
        return Sample(side.name, None, clock.phases, f"{type(why).__name__}: {why}")
    steps = split(clock.phases, clock.steps)
    return Sample(side.name, clock.total, clock.phases, None, steps, clock.image_bytes)


def remove(side, machine, clock: Clock) -> None:
    side.delete(machine)
    clock.mark("delete")
    if held := side.left(machine):
        raise WrongWork(f"the runtime still holds {held} of {machine}")


def one_create(side) -> Sample:
    word = nonce()

    def work(clock: Clock) -> None:
        machine = side.create(clock, word)
        try:
            side.run(machine, word)
            clock.mark("exec")
            clock.finish()
        finally:
            remove(side, machine, clock)

    return sample(side, work)


def warmed(sides: list) -> list[Sample]:
    """Each side's first create. Its timing is left out, and its failure is not."""
    taken = [one_create(side) for side in sides]
    return [
        replace(s, ms=None, phases={}, error=f"warmup: {s.error}")
        for s in taken
        if s.error
    ]


def one_exec(side, machine: Any) -> Sample:
    word = nonce()

    def work(clock: Clock) -> None:
        side.run(machine, word)
        clock.mark("exec")
        clock.finish()

    return sample(side, work)


def one_start(side, holder: dict) -> Sample:
    word = nonce()

    def work(clock: Clock) -> None:
        holder["machine"] = side.start(holder["machine"], clock)
        side.run(holder["machine"], word)
        clock.mark("exec")
        clock.finish()
        side.stop(holder["machine"])
        clock.mark("stop")

    return sample(side, work)


def one_resume(side, holder: dict) -> Sample:
    """Resume to the first exec. The suspend before it and the exec after it are
    phases of their own, outside that total."""
    words = nonce(), nonce()

    def work(clock: Clock) -> None:
        clock.image_bytes = side.suspend(holder["machine"])
        clock.mark("suspend")
        clock.restart()
        holder["machine"] = side.resume(holder["machine"], clock)
        side.run(holder["machine"], words[0])
        clock.mark("exec")
        clock.finish()
        side.run(holder["machine"], words[1])
        clock.mark("second_exec")

    return sample(side, work)


@contextmanager
def running(side, taken: list[Sample]) -> Iterator[dict]:
    """One machine for a whole run. A removal that fails joins the run's samples."""
    holder = {"machine": side.create(Clock(), nonce())}
    try:
        yield holder
    finally:
        gone = sample(side, lambda clock: remove(side, holder["machine"], clock))
        if gone.error:
            taken.append(gone)


@contextmanager
def all_running(sides: list, taken: list[Sample]) -> Iterator[dict]:
    with ExitStack() as stack:
        yield {side: stack.enter_context(running(side, taken)) for side in sides}


def turns(sides: list, count: int, once: Callable, holding: dict | None = None):
    """One error voids a run, so a run stops there and spares a shared engine."""
    taken = []
    for _ in range(count):
        for side in sides:
            taken.append(once(side, holding[side]) if holding else once(side))
            if taken[-1].error:
                return taken
    return taken


def create_exec(sides: list, count: int) -> list[Sample]:
    return turns(sides, count, one_create)


def exec_(sides: list, count: int) -> list[Sample]:
    taken: list[Sample] = []
    with all_running(sides, taken) as holders:
        machines = {side: holder["machine"] for side, holder in holders.items()}
        taken += turns(sides, count, one_exec, machines)
    return taken


def start_exec(sides: list, count: int) -> list[Sample]:
    taken: list[Sample] = []
    with all_running(sides, taken) as holders:
        for side, holder in holders.items():
            side.stop(holder["machine"])
        taken += turns(sides, count, one_start, holders)
    return taken


def resume(sides: list, count: int) -> list[Sample]:
    taken: list[Sample] = []
    with all_running(sides, taken) as holders:
        taken += turns(sides, count, one_resume, holders)
    return taken


def burst(sides: list) -> tuple[list[Sample], float]:
    """Every machine is made, used, and removed. The rate counts all of it."""
    began = perf_counter()
    with ThreadPoolExecutor(len(sides)) as pool:
        taken = list(pool.map(one_create, sides))
    return taken, round(len(sides) / (perf_counter() - began), 2)


SCENARIOS = {
    "create-exec": create_exec, "start-exec": start_exec, "exec": exec_,
    "resume": resume,
    "raw": create_exec, "fake": create_exec,
}  # fmt: skip
