"""`make load-<name>`: the load tests of docs/spec/ops.md, on bench's plumbing."""

import asyncio
import json
import os
import subprocess
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, suppress
from copy import copy
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from math import inf
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep
from urllib.parse import quote

from hostbox.bench import slo
from hostbox.bench.report import percentiles
from hostbox.bench.run import (
    CannotMeasure,
    commit,
    host_facts,
    listening,
    own_hostboxd,
    text,
)
from hostbox.bench.scenarios import FAILED, one_create, sample
from hostbox.bench.sides import Hostbox, runtime_view
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import NAMES
from hostbox.domain.types import TRANSITIONAL_STATES
from hostbox.lock import holder
from hostbox.runtime.docker import INSTALL, INSTANCE
from hostbox.runtime.docker_socket import Engine
from hostbox.runtime.fake import TRAP_TERM, FakeRuntime

ROUND_SECONDS = 120
DISK_SECONDS = 330
KINDS = ("interactive", "batch")
PROC_STAT = Path("/proc/stat")
PRESSURE = Path("/proc/pressure/cpu")
SHARE_LIMIT = 0.5  # of the host's CPUs, or of the time, in either window
SHARE_MOVED = 0.1  # between the windows
HOST = ("busy", "total", "stalled", "waited")
SHARES = (
    ("otherShare", "other work's share of the host's CPUs"),
    ("stalledShare", "the share of the time a thread waited for a CPU"),
    ("waitedShare", "the share of the host's CPU time spent waiting for a disk"),
)


class Mine:
    """The client a run drives. It keeps the id of each machine its creates made."""

    def __init__(self, client: Client) -> None:
        self.client, self.made, self.stopped = client, set(), None
        self.ended, self.unproven = [], {}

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


class Daemon:
    """The run's own hostboxd. `kill` sends SIGKILL to the process id its pid file
    names, and `start` runs it again on the same data folder and port."""

    def __init__(self, kind: str, home: Path, url: str) -> None:
        self.kind, self.home, self.process = kind, home, None
        self.port = url.rsplit(":", 1)[1]

    def kill(self) -> None:
        if self.process is None:
            if not (pid := holder(self.home / "hostboxd.pid")):
                raise CannotMeasure("the run's hostboxd died before its kill")
            os.kill(pid, 9)
            os.waitpid(pid, 0)
        else:
            self.process.kill()
            self.process.wait(30)

    def start(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
        env |= dict.fromkeys(NAMES, str(self.home)) | {"HOSTBOX_PORT": self.port}
        with (self.home / "out.log").open("a") as log:
            argv = [sys.executable, "-m", "hostbox", "up", "--runtime", self.kind]
            self.process = subprocess.Popen(
                argv, cwd=slo.HERE, env=env, stdout=log, stderr=log
            )
        listening(self.process, self.home)

    def cpu(self) -> float | None:
        pid = self.process.pid if self.process else holder(self.home / "hostboxd.pid")
        return pid and cpu_time(pid)

    def stop(self) -> None:
        if self.process:
            self.process.terminate()
            self.process.wait(30)


class Run(Hostbox):
    def delete(self, machine: dict) -> None:
        gone = self.settled(self.client.delete(machine["id"], machine["id"]))
        self.client.ended.append(gone.get("updatedAt"))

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


def logged(client: Client, since: int) -> list[dict] | None:
    """The rows of `events` after `since` that name this run's machines."""
    rows = []
    try:
        while True:
            got = client.wait_events(since, None, 0)
            rows += [e for e in got["events"] if e["machineId"] in client.made]
            if not got["events"]:
                return rows
            since = got["last"]
    except FAILED as why:
        client.stop(why)
    return None


def earliest(rows: list[dict], kind: str) -> dict[str, dict]:
    return {e["machineId"]: e for e in reversed(rows) if e["kind"] == kind}


def p95(values: list[float]) -> float | None:
    return percentiles(values)["p95"] if values else None


def spike(client: Client, side: Hostbox, count=20, seconds=30.0):
    since = client.wait_events(None, None, 0)["last"]

    def one(i: int):
        sleep(i * seconds / count)
        return one_create(own(side))

    with ThreadPoolExecutor(count) as pool:
        taken = list(pool.map(one, range(count)))
    good = [s.phases for s in taken if s.error is None]
    grants = earliest(logged(client, since) or [], "slot_granted").values()
    waits = [e["data"]["waitMs"] for e in grants]
    if len(waits) < len(good):
        said = f"{len(waits)} grants logged for {len(good)} creates"
        waits, client.unproven["queue_wait_p95_ms"] = [], said
    return {
        "create_to_ready_p95_ms": p95([p["accept"] + p["converge"] for p in good]),
        "exec_p95_ms": p95([p["exec"] for p in good]),
        "queue_wait_p95_ms": p95(waits),
        "errors": len(taken) - len(good),
    }, [asdict(s) for s in taken]


def measured(client: Client, last: str, what: str) -> dict | None:
    """The first disk measurement that began after the stamp `last`. Stamps are
    whole seconds of one form, so text order is time order, and a second's sleep
    puts the reap's measurement in a later second. A reap that cannot measure keeps
    the old reading, and a hostboxd whose reap does not measure measures every 5
    minutes."""
    sleep(1)
    deadline = monotonic() + DISK_SECONDS
    client.reap()
    while ((disk := client.pool()["disk"]).get("measuredAt") or "") <= last:
        if monotonic() >= deadline:
            said = f"no measurement began after {what} in {DISK_SECONDS} s"
            client.unproven["disk_growth_gib"] = said
            return None
        sleep(5)
    return disk


def growth(client: Client, start: dict | None) -> float | None:
    """From the first reading after the run began to the first after its last
    delete ended."""
    if start is None:
        return None
    if None in client.ended:
        client.unproven["disk_growth_gib"] = "a delete did not say when it ended"
        return None
    disk = measured(client, max(client.ended, default=""), "the last delete")
    return disk and round(disk["usedGiB"] - start["usedGiB"], 1)


def cpu_time(pid: int) -> float | None:
    """A process's user and system CPU seconds, on Linux with those of the helpers
    it started and waited for: /proc there, `ps` elsewhere."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return sum(int(x) for x in fields[11:15]) / os.sysconf("SC_CLK_TCK")
    except OSError:
        said = text("ps", "-o", "time=", "-p", str(pid))
    if not said:
        return None
    days, _, clock = said.rpartition("-")
    seconds = sum(float(x) * 60**i for i, x in enumerate(reversed(clock.split(":"))))
    return int(days or 0) * 86400 + seconds


def host_cpu() -> dict:
    """The host's busy and total CPU seconds from /proc/stat, and the seconds some
    thread waited for a CPU from /proc/pressure/cpu, where the kernel keeps them."""
    said: dict = dict.fromkeys(HOST)
    tick = os.sysconf("SC_CLK_TCK")
    with suppress(OSError, ValueError):
        cpu = [int(x) for x in PROC_STAT.read_text().split("\n", 1)[0].split()[1:9]]
        user, nice, system, idle, iowait, irq, softirq, steal = cpu
        busy = user + nice + system + irq + softirq + steal
        total = (busy + idle + iowait) / tick
        said |= {"busy": busy / tick, "total": total, "waited": iowait / tick}
    with suppress(OSError, ValueError, IndexError):
        some = PRESSURE.read_text().split("\n", 1)[0]
        said["stalled"] = int(some.rsplit("total=", 1)[1]) / 1e6
    return said


def readings(began: float, span: float, read, done: Event) -> list[dict]:
    """The counters at a sixth and at five sixths of the minutes."""
    taken = []
    for tick in (span / 6, span * 5 / 6):
        if done.wait(max(0.0, began + tick - monotonic())):
            break
        taken.append(read())
    return taken


def window(good: list[tuple], low: dict, high: dict) -> dict:
    """The creates that began between two readings, and what the counters say
    the window held: hostboxd's CPU, other work's share of the host's CPUs once
    hostboxd's and the bench's own are taken out, and the time a thread waited."""
    ms = [ms for at, ms in good if low["at"] <= at < high["at"]]
    gone = {k: None if None in (low[k], high[k]) else high[k] - low[k] for k in low}
    cpu, other, stalled, waited = gone["hostboxd"], None, None, None
    if gone["total"] and gone.get("waited") is not None:
        waited = round(gone["waited"] / gone["total"], 3)
    if gone["total"] and cpu is not None:
        others = max(0.0, gone["busy"] - cpu - gone["bench"])
        other = round(others / gone["total"], 3)
    if gone["stalled"] is not None and gone["at"]:
        stalled = round(gone["stalled"] / gone["at"], 3)
    return {
        "between": [low["at"], high["at"]], "p95Ms": p95(ms), "creates": len(ms),
        "cpuSeconds": None if cpu is None else round(cpu, 3),
        "cpuPerCreateMs": round(cpu * 1000 / len(ms), 3)
        if ms and cpu is not None else None,
        "otherShare": other, "stalledShare": stalled, "waitedShare": waited,
    }  # fmt: skip


def windows(good: list[tuple], read: list[dict]) -> list[dict]:
    """The first and last sixth of the run, each between two readings: at 0 and a
    sixth of the minutes, and at five sixths and after the last create ended. A run
    that stopped before an edge has nothing in the windows past it."""
    read = [*read[:-1], *[read[-1]] * (5 - len(read))]
    return [window(good, read[0], read[1]), window(good, read[-2], read[-1])]


def drift(first: dict, last: dict) -> tuple:
    """Latency drift, unless other work could explain it. With no count of other
    work's CPU a drift may pass and never fail: load does not make a run faster."""
    if not (first["p95Ms"] and last["p95Ms"]):
        return None, None
    value = round(last["p95Ms"] / first["p95Ms"], 3)
    for key, what in SHARES:
        if None in (a := first.get(key), b := last.get(key)):
            continue
        if (high := max(a, b)) > SHARE_LIMIT:
            return None, f"{what} was {high:g} in a window, over {SHARE_LIMIT:g}"
        if abs(b - a) > SHARE_MOVED:
            by = f"by more than {SHARE_MOVED:g}"
            return None, f"{what} moved from {a:g} to {b:g}, {by}"
    if None in (first["otherShare"], last["otherShare"]):
        if value > slo.AS_OPS_SAYS["drift"]:
            no = "this host keeps no count of other work's CPU time"
            return None, f"drift {value:g}, but {no}, so other work could make it"
    return value, None


def churn(client: Client, side: Hostbox, minutes=60.0, workers=4):
    """The windows are the first and last sixth: 10 minutes of 60."""
    now = client.pool()
    began = max(now["disk"].get("measuredAt") or "", now.get("lastReconcileAt") or "")
    start = measured(client, began, "the run began")

    def read() -> dict:
        at, cpu = round(monotonic() - began, 3), side.daemon and side.daemon.cpu()
        host = host_cpu() if side.daemon else dict.fromkeys(HOST)
        return {"at": at, "hostboxd": cpu, "bench": sum(os.times()[:2]), **host}

    began, span, done = monotonic(), minutes * 60, Event()
    read_ = [read()]

    def loop(_):
        mine, taken = own(side), []
        while (at := monotonic() - began) < span:
            taken.append((round(at, 3), one_create(mine)))
            if taken[-1][1].error:
                break
        return taken

    with ThreadPoolExecutor(workers + 1) as pool:
        sampled = pool.submit(readings, began, span, read, done)
        each = pool.map(loop, range(workers))
        taken = sorted((x for mine in each for x in mine), key=lambda x: x[0])
        done.set()
        read_ += [*sampled.result(), read()]
    good = [(at, s.ms) for at, s in taken if s.error is None]
    first, last = windows(good, read_)
    value, why = drift(first, last)
    if not side.daemon:
        value, why = None, "a remote host's load is out of sight"
    if why:
        client.unproven["drift"] = why
    try:
        grew = growth(client, start)
    except FAILED as why:
        grew = client.stop(why)
    return {
        "first_window_p95_ms": first["p95Ms"], "last_window_p95_ms": last["p95Ms"],
        "drift": value, "disk_growth_gib": grew,
        "errors": sum(s.error is not None for _, s in taken),
    }, {"creates": [[at, s.ms, s.error] for at, s in taken], "readings": read_,
        "windows": [first, last]}  # fmt: skip


def order(sent: list[tuple[str, str]], joined: dict, granted: dict, ran) -> tuple | str:
    """Batch grants made while an interactive one waited, and while an earlier
    batch one waited. A machine waits from the `seq` of its `slot_wanted` row, when
    its operation joined the queue, to that of its `slot_granted` row, or for good
    without one. Why not, when the log lacks the grant of a machine that ran or the
    joining of one granted, as an older hostboxd's does."""
    if lost := len(set(ran) - granted.keys()):
        return f"slot_granted missing for {lost} of {len(ran)} machines that ran"
    if lost := len(granted.keys() - joined.keys()):
        return f"slot_wanted missing for {lost} of {len(granted)} machines granted"
    passed = out_of_order = 0
    for place, (id, kind) in enumerate(sent):
        if kind != "batch" or id not in granted:
            continue
        at = granted[id]
        waiting = [
            (i, k) for i, (w, k) in enumerate(sent)
            if joined.get(w, inf) < at < granted.get(w, inf)
        ]  # fmt: skip
        passed += any(k == "interactive" for _, k in waiting)
        out_of_order += any(k == "batch" and i < place for i, k in waiting)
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
    since = client.wait_events(None, None, 0)["last"]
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
    rows = logged(client, since) or []
    kinds = ("slot_wanted", "slot_granted")
    seqs = [{id: e["seq"] for id, e in earliest(rows, k).items()} for k in kinds]
    judged = order([(id, kind) for id, kind, _ in sent], *seqs, seen)
    if isinstance(judged, str):
        judged, why = (None, None), judged
        client.unproven |= {"interactive_passed": why, "batch_out_of_order": why}
    return {
        "interactive_wait_p95_ms": p95(waits["interactive"]),
        "batch_wait_p95_ms": p95(waits["batch"]),
        "interactive_passed": judged[0], "batch_out_of_order": judged[1],
        "errors": failed + count - len(seen),
    }, [[kind, at, *seen.get(id, ())] for id, kind, at in sent]  # fmt: skip


def gone(side: Hostbox, machine: dict):
    return sample(side, lambda _: side.delete(machine))


def in_flight(client: Client) -> dict[str, int]:
    """The run's active operations by type and phase: what a kill now cuts. One
    read, as a create that leaves its disk for a slot goes from running to queued."""
    ops = [o for o in client.operations() if o["state"] in ("queued", "running")]
    mine = [f"{o['type']} {o['phase']}" for o in ops if o["machineId"] in client.made]
    return dict(Counter(mine))


def converged(client: Client, side: Hostbox, began: float, waits=True) -> float | None:
    """Once slots equal instances and no operation of the run is active, but, if it
    `waits`, a create waiting for a slot while every slot is held."""
    allowed = {"create waiting_for_slot"} if waits else set()
    while monotonic() < began + ROUND_SECONDS:
        ops, pool = in_flight(client), client.pool()
        listed = len(asyncio.run(side.views()().list_instances()))
        held, full = pool["slots"]["held"], pool["slots"]["maxInstances"]
        if set(ops) <= allowed and (held >= full or not ops) and held == listed:
            return round((monotonic() - began) * 1000, 3)
        sleep(0.05)
    return None


def known(client: Client, id: str) -> dict:
    try:
        return client.machine(id)
    except HostboxError as why:
        if why.code != "not_found":
            raise
        return {"state": None}


def ended(client: Client, ids: set[str], failed: dict, last=False) -> None:
    """Keeps each machine that has come to rest other than `running`, or at the
    last reading has not come to `running`, before anything deletes it."""
    for id in sorted(ids - failed.keys()):
        machine = known(client, id)
        if machine["state"] != "running" and (
            last or machine["state"] not in TRANSITIONAL_STATES
        ):
            failed[id] = machine


def paid(client: Client, side: Hostbox, deleted: set, failed: dict) -> float | None:
    """A create not yet running is owed: deleting a machine of the run seen running
    frees a slot for it, and it must run before a later round deletes it."""
    began, ids = monotonic(), sorted(client.made - deleted - failed.keys())
    owed = {id for id in ids if known(client, id)["state"] != "running"}
    for id in [id for id in ids if id not in owed][: len(owed)]:
        client.delete(id, id)
        deleted.add(id)
    while monotonic() < began + ROUND_SECONDS and any(
        known(client, id)["state"] in TRANSITIONAL_STATES for id in owed
    ):
        sleep(0.05)
    ended(client, owed, failed, last=True)
    return converged(client, side, began, waits=False)


def kill_api(client: Client, side: Hostbox, kills=3, count=None):
    """Each round sends one create more than the pool's slots, deletes the last
    round's machines, and kills hostboxd while that is in flight. A create still
    waits for a slot then, and is paid a slot once hostboxd converges."""
    extra = {"templateId": side.template} if side.template else {}
    count = count or client.host()["pool"]["maxInstances"] + 1
    deleted, taken, failed = set(), [], {}
    for k in range(kills):
        left = sorted(client.made - deleted)
        for i in range(count):
            client.create({"name": f"{side.prefix}-{k}-{i}"} | extra)
        for id in left:
            client.delete(id, id)
            deleted.add(id)
        cut = in_flight(client)
        side.daemon.kill()
        began = monotonic()
        side.daemon.start()
        took = converged(client, side, began)
        ended(client, client.made - deleted, failed)
        owed = paid(client, side, deleted, failed)
        whole = None if None in (took, owed) else round((monotonic() - began) * 1000, 3)
        taken.append({"inFlight": cut, "convergedMs": took, "paidMs": owed,
                      "idleMs": whole})  # fmt: skip
    unexplained = sorted(
        {id for id in deleted if known(client, id)["state"] != "deleted"}
        | {id for id, m in failed.items() if not (m.get("lastError") or {}).get("code")}
    )
    times = [k["idleMs"] for k in taken]
    idle = [n for n, k in enumerate(taken, 1) if not k["inFlight"]]
    if None in times:
        said = f"{times.count(None)} kills did not converge in {ROUND_SECONDS} s"
        client.unproven["converge_ms"] = said
    elif idle:
        client.unproven["converge_ms"] = f"kill {idle[0]} found no operation in flight"
    elif not times:
        client.unproven["converge_ms"] = "the run made no kill"
    return {
        "converge_ms": None if None in times or idle or not times else max(times),
        "unconverged": sum((k["convergedMs"], k["paidMs"]).count(None) for k in taken),
        "unexplained": len(unexplained), "errors": len(failed),
    }, {"kills": taken, "unexplained": unexplained,
        "failed": sorted(failed)}  # fmt: skip


def started(client: Client, machine: str) -> bool:
    began = monotonic()
    while monotonic() < began + ROUND_SECONDS:
        if not client.exec(machine, {"argv": ["cat", "/data/armed"]})["exitCode"]:
            return True
        sleep(0.05)
    return False


def lose_instances(client: Client, side: Hostbox, count=4):
    """Kills every instance of the run's machines while an exec it saw start runs."""
    extra = {"templateId": side.template} if side.template else {}
    made = [side.settled(client.create({"name": f"{side.prefix}-{i}"} | extra))
            for i in range(count)]  # fmt: skip
    up, said = {m["id"] for m in made if m["state"] == "running"}, {}

    def hold() -> None:
        try:
            got = client.exec(min(up), {"argv": ["bash", "-c", TRAP_TERM]})
            said["exec"] = f"exit {got['exitCode']}"
        except Exception as why:
            said["exec"] = f"{type(why).__name__}: {why}"

    (held := Thread(target=hold, daemon=True)).start() if up else None
    ran = up and started(client, min(up))
    if said:
        early = f"ended before the kill: {said['exec']}"
    else:
        early = None if ran or not up else f"it did not start in {ROUND_SECONDS} s"
    listed = asyncio.run(side.views()().list_instances())
    if said and not early:  # it ended while the runtime was listed
        early = f"ended before the kill: {said['exec']}"
    began = monotonic()
    side.lose([i.instance_id for i in listed if i.machine_id in up])
    taken = {}
    while len(taken) < len(up) and monotonic() < began + ROUND_SECONDS:
        for m in client.machines():
            code = (m.get("lastError") or {}).get("code")
            if m["id"] in up and m["state"] == "stopped" and code == "instance_lost":
                taken.setdefault(m["id"], round((monotonic() - began) * 1000, 3))
        sleep(0.05)
    if lost := len(up) - len(taken):
        why = f"{lost} of {len(up)} not stopped with instance_lost in {ROUND_SECONDS} s"
        client.unproven["instance_lost_ms"] = why
    held.join(5) if up else None
    exec = f"running at the kill, then {said.get('exec', 'still running')}"
    if early or not up:
        exec = f"not exercised: {early or 'no machine ran'}"
    return {
        "instance_lost_ms": None if lost or not up else max(taken.values()),
        "unexplained": lost, "errors": count - len(up),
    }, {"machines": taken, "exec": exec}  # fmt: skip


async def docker_kill(install_id: str, instances: list[str]) -> None:
    """`docker kill`, of this install's containers of these instances alone."""
    engine = Engine()
    for instance in instances:
        labels = [f"{INSTALL}={install_id}", f"{INSTANCE}={instance}"]
        query = quote(json.dumps({"label": labels}))
        _, found = await engine.request("GET", f"/containers/json?filters={query}")
        for container in found:
            await engine.request("POST", f"/containers/{container['Id']}/kill")


def lose(daemon, install_id: str, instances: list[str]) -> None:
    """The fake's instances live in hostboxd, so it goes down while they are lost."""
    if daemon.kind == "docker":
        return asyncio.run(docker_kill(install_id, instances))
    daemon.kill()
    fake = FakeRuntime(None, install_id, state_dir=daemon.home / "fake")
    for instance in instances:
        fake.die(instance)
    if saving := fake._save():
        saving.result()
    daemon.start()


SCENARIOS = {"spike": spike, "churn": churn, "queue": queue, "kill-api": kill_api}
SCENARIOS["lose-instances"] = lose_instances


def counted(pool: dict) -> tuple[int, int]:
    orphans = pool["orphans"]["instances24h"] + pool["orphans"]["disks"]
    return orphans, pool["invariantViolations"]


def measure(name: str, settings: dict) -> dict:
    with ExitStack() as stack:
        if os.environ.get("HOSTBOX_URL"):
            if name in ("kill-api", "lose-instances"):
                sys.exit(f"load: {name} kills what it starts; unset HOSTBOX_URL")
            client, views, daemon = Mine(Client.from_env()), lambda: None, None
            side = Remote(client, views)
            host = {"remote": True, "version": client.healthz()["version"]}
        else:
            kind = os.environ.get("HOSTBOX_LOAD_RUNTIME", "fake")
            hostboxd, data = stack.enter_context(own_hostboxd(kind))
            daemon, client = Daemon(kind, data, hostboxd.url), Mine(hostboxd)
            stack.callback(daemon.stop)
            install = client.host()["installId"]
            views = partial(runtime_view, kind, install, data)
            side, host = Run(client, views()), host_facts()
            side.lose = partial(lose, daemon, install)
        side.views, side.daemon = views, daemon
        stack.callback(side.sweep)
        about, before = client.host(), counted(client.pool())
        try:
            values, samples = SCENARIOS[name](client, side, **settings)
        except (*FAILED, CannotMeasure) as why:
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
        "unproven": client.unproven,
    }  # fmt: skip


def verdicts(run: dict, targets: dict) -> list[tuple[str, bool]]:
    said = []
    for measure, value in run["values"].items():
        key = run["scenario"], run["runtime"]["kind"], measure
        limit = targets.get(key, slo.target(measure, []))
        word = "no target yet" if limit is None else slo.verdict([value], limit)
        good = word != "fail"
        pair = f"{slo.figure(value)} against {slo.figure(limit)}"
        why = run.get("unproven", {}).get(measure)
        said.append((f"{measure} {pair} {word}" + (f": {why}" if why else ""), good))
    return said


def evidence(run: dict) -> list[str]:
    """What a run records without judging it."""
    samples = run.get("samples")
    if not (isinstance(samples, dict) and samples.get("windows")):
        return []
    ms = [slo.figure(w["cpuPerCreateMs"]) for w in samples["windows"]]
    each = " and ".join(f"{x} ms" for x in ms)
    said = f"hostboxd's CPU per create {each} in the first and last windows"
    return [f"{said}, evidence with no target"]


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
    for line in [line for line, _ in said] + evidence(run):
        print(f"load: {name} {line}")
    if run.get("stopped"):
        print(f"load: {name} stopped {run['stopped']} fail")
    print(f"load: wrote {file}")
    return 0 if all(good for _, good in said) and not run.get("stopped") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
