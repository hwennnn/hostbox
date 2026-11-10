"""`make load-<name>`: the load tests of docs/spec/ops.md, on bench's plumbing."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from copy import copy
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from time import monotonic, sleep

from hostbox.bench import slo
from hostbox.bench.report import percentiles
from hostbox.bench.run import commit, host_facts, own_hostboxd
from hostbox.bench.scenarios import FAILED, one_create, sample
from hostbox.bench.sides import Hostbox, runtime_view
from hostbox.client.client import Client

ROUND_SECONDS = 120
KINDS = ("interactive", "batch")


class Mine:
    """The client a run drives. It keeps the id of each machine its creates made."""

    def __init__(self, client: Client) -> None:
        self.client, self.made, self.stopped = client, set(), None

    def stop(self, why: Exception) -> None:
        """The first failure outside a sample ends the test, and the run keeps it."""
        said = f"{getattr(why, 'code', type(why).__name__)}: {why}"
        self.stopped = self.stopped or said

    def create(self, body: dict) -> dict:
        answer = self.client.create(body)
        self.made.add(answer["machineId"])
        return answer

    def __getattr__(self, name: str):
        return getattr(self.client, name)


class Run(Hostbox):
    def create(self, clock, nonce: str) -> dict:
        machine = super().create(clock, nonce)
        clock.phases["queue"] = waited(machine)
        return machine

    def sweep(self) -> None:
        """Only by id: a host may hold other people's machines, whatever their names."""
        with suppress(*FAILED):
            for machine in self.client.machines():
                if machine["id"] in self.client.made:
                    with suppress(*FAILED):
                        self.delete(machine)


class Remote(Run):
    def left(self, machine: dict) -> int:
        """A remote host's runtime is out of sight: its reconciler counts orphans."""
        return 0


def own(side: Hostbox) -> Hostbox:
    """A runtime's asyncio locks belong to one event loop, so one view a thread."""
    mine = copy(side)
    mine.view = side.views()
    return mine


def waited(machine: dict) -> float | None:
    """Accepted to granted: `createdAt` to `runStartedAt`, which the API gives
    in whole seconds, so the wait is whole seconds too."""
    times = machine.get("createdAt"), machine.get("runStartedAt")
    if None in times:
        return None
    began, granted = map(datetime.fromisoformat, times)
    return (granted - began).total_seconds() * 1000


def p95(values: list[float]) -> float | None:
    return percentiles(values)["p95"] if values else None


def spike(client: Client, side: Hostbox, count=20, seconds=30.0):
    def one(i: int):
        sleep(i * seconds / count)
        return one_create(own(side))

    with ThreadPoolExecutor(count) as pool:
        taken = list(pool.map(one, range(count)))
    good = [s.phases for s in taken if s.error is None]
    waits = [p["queue"] for p in good if p.get("queue") is not None]
    return {
        "create_to_ready_p95_ms": p95([p["accept"] + p["converge"] for p in good]),
        "exec_p95_ms": p95([p["exec"] for p in good]),
        "queue_wait_p95_ms": p95(waits),
        "errors": len(taken) - len(good),
    }, [asdict(s) for s in taken]


def churn(client: Client, side: Hostbox, minutes=60.0, workers=4):
    """The windows are the first and last sixth: 10 minutes of 60. Disk growth is
    left unmeasured: `/pool` gives the last disk measurement, up to 5 minutes old,
    and not when it was made, so no reading is known to follow the last delete."""
    began, span = monotonic(), minutes * 60

    def loop(_):
        mine, taken = own(side), []
        while (at := monotonic() - began) < span:
            taken.append((round(at, 3), one_create(mine)))
            if taken[-1][1].error:
                break
        return taken

    with ThreadPoolExecutor(workers) as pool:
        each = pool.map(loop, range(workers))
        taken = sorted((x for mine in each for x in mine), key=lambda x: x[0])
    good = [(at, s.ms) for at, s in taken if s.error is None]
    first = p95([ms for at, ms in good if at < span / 6])
    last = p95([ms for at, ms in good if at >= span * 5 / 6])
    return {
        "first_window_p95_ms": first, "last_window_p95_ms": last,
        "drift": round(last / first, 3) if first and last else None,
        "disk_growth_gib": None,
        "errors": sum(s.error is not None for _, s in taken),
    }, [[at, s.ms, s.error] for at, s in taken]  # fmt: skip


def order(sent: list[tuple[str, str]], rounds: list[list[str]]) -> tuple | None:
    """Batch grants made while an interactive one waited, and while an earlier
    batch one waited. Round 0 is granted before any interactive one is sent and
    while no one waits. None when a later round saw two grants, whose order
    between them no one saw."""
    if any(len(seen) > 1 for seen in rounds[1:]):
        return None
    kind, place = dict(sent), {id: i for i, (id, _) in enumerate(sent)}
    done, passed, out_of_order = set(), 0, 0
    for turn, seen in enumerate(rounds):
        done |= set(seen)
        waiting = [id for id, _ in sent if id not in done]
        for id in (id for id in seen if kind[id] == "batch"):
            passed += turn > 0 and any(kind[w] == "interactive" for w in waiting)
            out_of_order += any(
                kind[w] == "batch" and place[w] < place[id] for w in waiting
            )
    return passed, out_of_order


def admitted(client: Client, before: dict, asking: int) -> tuple[int, dict]:
    """The grants since `before`, once each of `asking` new machines holds a slot
    or waits in the queue: what the pool's slots, memory, and CPU really admit."""
    deadline = monotonic() + ROUND_SECONDS
    while True:
        pool = client.pool()
        grants = pool["slots"]["held"] - before["slots"]["held"]
        waiting = sum(pool["queue"][k] - before["queue"][k] for k in KINDS)
        if grants + waiting >= asking or monotonic() > deadline:
            return max(grants, 0), pool
        sleep(0.02)


def running(client: Client, mine: set, seen: dict, want: int) -> list[dict]:
    """This run's machines newly running, once there are `want` of them."""
    deadline = monotonic() + ROUND_SECONDS
    while want:
        running = client.machines(state="running")
        new = [m for m in running if m["id"] in mine and m["id"] not in seen]
        if len(new) >= want or monotonic() > deadline:
            return new
        sleep(0.02)
    return []


def granted(client: Client, mine: set, seen: dict) -> list[str]:
    """This run's machines newly holding a slot, when none of its own does and
    other people's machines hold them all: up to ROUND_SECONDS for one to free."""
    deadline = monotonic() + ROUND_SECONDS
    while monotonic() <= deadline:
        rows = client.machines()
        new = [m["id"] for m in rows if m["id"] in mine - seen.keys() and m["slotHeld"]]
        if new:
            return new
        sleep(0.02)
    return []


def queue(client: Client, side: Hostbox, count=1000, interactive=20):
    """Free one slot, then take the grants its delete made: each round after the first
    is one freed slot, so the rounds are the order the grants came in. A grant is
    made by the time its delete returns. From then until the next delete, the
    test reads the pool and waits for the grants to run: that is its own pacing,
    so the clock every wait is read on leaves it out."""
    began, paced, sent, before = monotonic(), 0.0, [], client.pool()
    extra = {"templateId": side.template} if side.template else {}

    def clock() -> float:
        return round(monotonic() - began - paced, 3)

    for i in range(count):
        kind = "interactive" if i >= count - interactive else "batch"
        try:
            body = {"name": f"{side.prefix}-{i}", "priority": kind} | extra
            answer = client.create(body)
        except FAILED as why:
            client.stop(why)
            break
        sent.append((answer["machineId"], kind, clock()))
    mine, seen, rounds, held, failed = {id for id, _, _ in sent}, {}, [], [], 0
    asking, at, pause = len(sent), None, None
    while not failed:
        try:
            grants, before = admitted(client, before, asking)
            if pause is None:
                at, pause = clock(), monotonic()
            new = running(client, mine, seen, grants)
        except FAILED as why:
            client.stop(why)
            break
        if not new and not held and len(seen) < len(sent):
            try:
                ids, at = granted(client, mine, seen), clock()
                pause, new = monotonic(), running(client, mine, seen, len(ids))
                before = client.pool()
            except FAILED as why:
                client.stop(why)
                break
        if new:
            seen |= {m["id"]: (len(rounds), at) for m in new}
            rounds.append([m["id"] for m in new])
            held += new
        if not held:
            break
        paced += monotonic() - pause
        before["slots"]["held"] -= 1
        failed += gone(side, held.pop(0)).error is not None
        asking, at, pause = 0, clock(), monotonic()
    waits = {"interactive": [], "batch": []}
    for id, kind, at in sent:
        if id in seen:
            waits[kind].append(round((seen[id][1] - at) * 1000, 3))
    judged = order([(id, kind) for id, kind, _ in sent], rounds) or (None, None)
    return {
        "interactive_wait_p95_ms": p95(waits["interactive"]),
        "batch_wait_p95_ms": p95(waits["batch"]),
        "interactive_passed": judged[0], "batch_out_of_order": judged[1],
        "errors": failed + count - len(seen),
    }, [[kind, at, *seen.get(id, ())] for id, kind, at in sent]  # fmt: skip


def gone(side: Hostbox, machine: dict):
    return sample(side, lambda _: side.delete(machine))


SCENARIOS = {"spike": spike, "churn": churn, "queue": queue}


def counted(pool: dict) -> tuple[int, int]:
    orphans = pool["orphans"]["instances24h"] + pool["orphans"]["disks"]
    return orphans, pool["invariantViolations"]


def measure(name: str, settings: dict) -> dict:
    with ExitStack() as stack:
        if os.environ.get("HOSTBOX_URL"):
            client, views = Mine(Client.from_env()), lambda: None
            side = Remote(client, views)
            host = {"remote": True, "version": client.healthz()["version"]}
        else:
            kind = os.environ.get("HOSTBOX_LOAD_RUNTIME", "fake")
            hostboxd, data = stack.enter_context(own_hostboxd(kind))
            client = Mine(hostboxd)
            views = partial(runtime_view, kind, client.host()["installId"], data)
            side, host = Run(client, views()), host_facts()
        side.views = views
        stack.callback(side.sweep)
        about, before = client.host(), counted(client.pool())
        try:
            values, samples = SCENARIOS[name](client, side, **settings)
        except FAILED as why:
            values, samples = {"errors": 1}, client.stop(why) or []
        try:
            client.reap()
            after = zip(counted(client.pool()), before, strict=True)
            orphans, broken = (max(0, a - b) for a, b in after)
        except FAILED as why:
            orphans = broken = client.stop(why)
    return {
        "scenario": name, "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": commit(), "host": host, "runtime": about["runtime"],
        "pool": about["pool"], "settings": settings, "values": values | {
            "orphans": orphans, "invariant_violations": broken,
        }, "samples": samples, "stopped": client.stopped,
    }  # fmt: skip


def verdicts(run: dict, targets: dict) -> list[tuple[str, bool]]:
    said = []
    for measure, value in run["values"].items():
        key = run["scenario"], run["runtime"]["kind"], measure
        limit = targets.get(key, slo.target(measure, []))
        word = "no target yet" if limit is None else slo.verdict([value], limit)
        good = word != "fail"
        pair = f"{slo.figure(value)} against {slo.figure(limit)}"
        said.append((f"{measure} {pair} {word}", good))
    return said


def main(argv: list[str]) -> int:
    name, *pairs = argv
    if name == "table":
        slo.rewrite()
        return 0
    asked = dict(pair.split("=", 1) for pair in pairs)
    out = Path(asked.pop("out", slo.FRESH))
    if out.resolve() == slo.RUNS.resolve():
        sys.exit(f"load: {out} holds promoted runs; a pull request moves a run there")
    settings = {key: json.loads(value) for key, value in asked.items()}
    targets, run = slo.targets(slo.RUNS), measure(name, settings)
    stamp = run["at"].replace(":", "").replace("-", "")[:15]
    file = out / f"{name}-{run['runtime']['kind']}-{stamp}.json"
    out.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(run) + "\n")
    said = verdicts(run, targets)
    for line, _ in said:
        print(f"load: {name} {line}")
    if run.get("stopped"):
        print(f"load: {name} stopped {run['stopped']} fail")
    print(f"load: wrote {file}")
    return 0 if all(good for _, good in said) and not run.get("stopped") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
