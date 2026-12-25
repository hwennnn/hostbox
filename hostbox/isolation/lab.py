"""Coordinate isolation checks and collect evidence from neighbouring guests."""

import json
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from statistics import quantiles
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

from hostbox.client.client import Client, HostboxError

TICK_SECONDS = 0.2
SLOWDOWN_BOUND = 3
HEALTH_SECONDS = 1
NEIGHBOUR_WORK = (
    "dd if=/dev/zero of=/data/neighbour bs=4k count=1 conv=fsync status=none"
    " && cat /data/neighbour >/dev/null"
)
SPENT = "cat /sys/fs/cgroup/cpu.stat; head -n 1 /proc/stat"
CPU_ROSE, STEAL_MOVED = 1.3, 0.1
DISK_GIB = 1
MACHINE_MIB = 256
ROOMLESS = "no room for its machines: "


class DidNotRun(Exception):
    """An attack that never ran says nothing about a limit."""


class NoRoom(Exception):
    """The disk budget or a machine limit refused the row's machines before any of its
    checks ran: the install's state, which says nothing about the wall."""


def crowd_room(client: Client, crowd: int) -> str | None:
    """Why the pool cannot hold a crowded row's machines, read before it makes one:
    a neighbour, an attacker, the crowd, and a third once the spin ends, each in a slot
    and on a disk the budget holds beside what disks, snapshots, and on Firecracker
    every template root but base's already take, the suite's copy of base among them,
    as a create counts them. None when it can."""
    host, need = client.host(), crowd + 3
    who = f"its {need} machines, a neighbour, an attacker, a crowd of {crowd}"
    who += ", and a third"
    if need > (slots := host["pool"]["maxInstances"]):
        return f"{who}, need {need} slots, and the pool holds {slots}"
    if not host["capabilities"]["diskLimit"]:
        return None
    # The pool's count is everyone's, as the create's own; a token lists only its own.
    disk = client.request("GET", "/v1/pool")["disk"]
    held, budget = disk["heldGiB"], host["limits"]["diskBudgetGiB"]
    roots = 0
    if host["runtime"]["kind"] == "firecracker":
        listed = client.request("GET", "/v1/templates")["templates"]
        roots = sum(x["bytes"] or 0 for x in listed if x["id"] != "base") / 2**30
    if (free := budget - held - roots) >= need * DISK_GIB:
        return None
    return (
        f"{who}, need {need * DISK_GIB} GiB, and the disk budget of {budget} GiB has "
        f"{free:.1f} GiB free: disks and snapshots hold {held} GiB, and template "
        f"roots {roots:.1f} GiB"
    )


def busy(client: Client, attacks, crowd: int) -> str | None:
    """Why other machines leave no room now for the row that makes the most at once, or
    None. Its creates would wait in the queue behind them, and say nothing. A pool too
    small with nothing on it is each row's to say."""
    mem = vcpus = need = 0
    for attack in attacks:
        lone = 2 + (crowd if attack.needs_crowd else 0)  # a neighbour, a third, a crowd
        need = max(need, lone + 1)
        mem = max(mem, lone * MACHINE_MIB + attack.mem_mib)
        vcpus = max(vcpus, lone + attack.vcpus)
    slots = client.request("GET", "/v1/pool")["slots"]
    if not (held := slots["held"]):
        return None
    most = slots["maxInstances"]
    if (over := held + need - most) > 0 and need <= most:
        first = "your machine" if held == 1 else f"{min(over, held)} of them"
        which = f"stop {first} first"
    elif (
        slots["memReservedMiB"] + mem > slots["memBudgetMiB"] >= mem
        or slots["vcpusReserved"] + vcpus > slots["vcpuBudget"] >= vcpus
    ):
        which = "stop them first" if held > 1 else "stop your machine first"
    else:
        return None
    machines = "1 machine holds" if held == 1 else f"{held} machines hold"
    return (
        f"no room for the check: it runs up to {need} machines at once, of {mem} MiB "
        f"and {vcpus} vCPUs in all, and {machines} {held} of {most} slots, "
        f"{slots['memReservedMiB']} of {slots['memBudgetMiB']} MiB, and "
        f"{slots['vcpusReserved']} of {slots['vcpuBudget']} vCPUs: {which} on "
        "the host being checked. Stopping a machine keeps its disk"
    )


def finished(ran: dict) -> dict:
    if ran["exitCode"] != 0 or not ran["stdout"]:
        raise DidNotRun(f"exit {ran['exitCode']}: {ran['stderr'][:200]!r}")
    return ran


def evidence_in(ran: dict) -> dict:
    last = finished(ran)["stdout"].splitlines()[-1]
    try:
        return json.loads(last)
    except ValueError as why:
        raise DidNotRun(f"no evidence in {last[:200]!r}") from why


def p95(samples: list[float]) -> float:
    return quantiles(samples, n=20)[-1]


def neighbour_slowed(
    before: list[float], during: list[float], after: list[float] | None = None
) -> bool:
    """Whether the watch's p95 passed the bound over the slower calm window: a host
    that slows a calm window can slow the neighbour that much with no attack."""
    calm = max(p95(before), p95(after) if after else 0)
    return p95(during) > SLOWDOWN_BOUND * calm


def host_signs(spent: list) -> tuple[dict, str | None]:
    """What a busy host under the guests would show between the baseline and the
    watch, for whoever reads a slowed neighbour: the neighbour's CPU per second, which
    a hypervisor that reports no steal charges to the guest, and its CPUs' steal. It
    never decides a row, since an attack can move both."""
    seen, why = {}, []
    (used0, steal0, at0), (used1, steal1, at1), (used2, steal2, at2) = spent
    if None not in (used0, used1, used2) and used1 > used0:
        rose = (used2 - used1) / (at2 - at1) / ((used1 - used0) / (at1 - at0))
        seen["neighbour_cpu_per_second"] = round(rose, 2)
        if rose >= CPU_ROSE:
            why.append(f"it used {rose:.2f} times the CPU each second it did before")
    if None not in (steal0, steal1, steal2):
        before, during = (
            (b[0] - a[0]) / max(1, b[1] - a[1])
            for a, b in ((steal0, steal1), (steal1, steal2))
        )
        seen["steal_moved"] = round(during - before, 3)
        if during - before > STEAL_MOVED:
            why.append(f"steal rose by {during - before:.0%} of its CPUs' time")
    if not why:
        return seen, None
    said = ", and ".join(why)
    return seen, (
        f"{said[0].upper()}{said[1:]}, which a busy host under this virtual machine "
        "also causes: run again on a quiet host before reading this as hostbox's"
    )


class Loop(Thread):
    """Runs one piece of work every tick, and keeps how each run went."""

    def __init__(self, work: Callable[[], object]) -> None:
        super().__init__(daemon=True)
        self.work, self.halt = work, Event()
        self.took: list[float] = []
        self.failed: list[str] = []

    def run(self) -> None:
        while not self.halt.is_set():
            began = monotonic()
            try:
                self.work()
            except (HostboxError, AssertionError) as why:
                self.failed.append(repr(why))
            self.took.append(monotonic() - began)
            self.halt.wait(max(0, TICK_SECONDS - self.took[-1]))

    def finish(self) -> "Loop":
        self.halt.set()
        self.join()
        return self


@dataclass
class Report:
    evidence: dict
    problems: list[str] = field(default_factory=list)
    numbers: dict = field(default_factory=dict)
    unproven: str | None = None


class Lab:
    """Machines for one attack, reached only through hostboxd."""

    def __init__(
        self, client: Client, template: str = "base", watch_seconds: int = 30,
        baseline_seconds: int = 10, crowd: int = 0, data: Path | None = None,
        guest_root: str | None = None,
    ) -> None:  # fmt: skip
        self.client, self.template, self.crowd = client, template, crowd
        self.watch_seconds, self.baseline_seconds = watch_seconds, baseline_seconds
        self.run_id = uuid4().hex[:8]
        self.made: dict[str, str] = {}
        self.data, self.guest_root = data, guest_root
        self.disk_limit = client.host()["capabilities"]["diskLimit"]
        self.egress: dict | None = None
        self.host_listener: int | None = None
        self.secrets: list[str] = []
        self.caused: list[str] = []  # anonymous volumes the engine made
        self.begun, self.seen = False, []  # what the checks saw fail, if it ends early

    @property
    def proxy(self) -> str:
        return f"hostbox-egress-{self.client.host()['installId']}"

    def machine(self, role: str, mem_mib: int = MACHINE_MIB, vcpus: int = 1) -> str:
        if role not in self.made:
            name = f"attack-{self.run_id}-{role}"
            self.made[role] = name
            try:
                self.client.settle(self.client.create({
                    "name": name, "templateId": self.template, "memMiB": mem_mib,
                    "vcpus": vcpus, "persistentDiskGiB": DISK_GIB,
                } | ({"egress": self.egress} if self.egress else {})
                  | ({"secrets": self.secrets} if self.secrets else {})))  # fmt: skip
            except HostboxError as why:  # a rate or a full queue is retryable
                full = why.code == "quota_exceeded" and not why.retryable
                if full and not self.begun:
                    raise NoRoom(why.message) from why
                raise
        return self.made[role]

    def container(self, machine: str) -> str:
        return f"hostbox-{self.client.machine(machine)['id']}"

    def run(self, machine: str, script: str, seconds: int = 120, **values) -> dict:
        given = "".join(f"{key} = {value!r}\n" for key, value in values.items())
        body = {"argv": ["python3", "-"], "stdin": given + script}
        return self.client.exec(machine, body | {"timeoutSeconds": seconds})

    def told(self, machine: str, script: str, seconds: int = 120, **values) -> dict:
        return evidence_in(self.run(machine, script, seconds, **values))

    def run_as_root(
        self, machine: str, script: str, seconds: int = 120, **values
    ) -> dict:
        if self.guest_root is None:
            raise DidNotRun("this template has no way to root in the guest")
        given = "".join(f"{key} = {value!r}\n" for key, value in values.items())
        argv = [self.guest_root, "-p", "-c", "exec python3 -"]
        body = {"argv": argv, "stdin": given + script, "timeoutSeconds": seconds}
        return self.client.exec(machine, body)

    def told_as_root(
        self, machine: str, script: str, seconds: int = 120, **values
    ) -> dict:
        return evidence_in(self.run_as_root(machine, script, seconds, **values))

    def counters(self, machine: str, file: str) -> dict[str, int]:
        said = self.client.exec(machine, {"cmd": f"cat /sys/fs/cgroup/{file}"})
        pairs = (line.split() for line in finished(said)["stdout"].splitlines())
        return {key: int(value) for key, value in pairs}

    def during(
        self, machine: str, script: str, then: Callable[[], dict], **values
    ) -> tuple[dict, dict]:
        ready = {"cmd": "test -e /tmp/ready"}
        with ThreadPoolExecutor(1) as attack:
            running = attack.submit(self.told, machine, script, **values)
            while not running.done() and self.client.exec(machine, ready)["exitCode"]:
                sleep(TICK_SECONDS)
            seen = then()
            return running.result(), seen

    def spent(self, machine: str) -> tuple:
        """The machine's CPU microseconds so far, and the steal and all the ticks of
        the CPUs it sees, each None where it cannot say, with when they were read."""
        try:
            said = self.client.exec(machine, {"cmd": SPENT})["stdout"].splitlines()
        except HostboxError:
            said = []
        used = [int(line.split()[1]) for line in said if line.startswith("usage_usec ")]
        cpu = [line.split()[1:] for line in said if line.startswith("cpu ")]
        ticks = cpu and len(cpu[0]) >= 8 and (int(cpu[0][7]), sum(map(int, cpu[0])))
        return (used or [None])[0], ticks or None, monotonic()

    def neighbour_work(self, neighbour: str) -> Callable[[], None]:
        client = Client(self.client.url, self.client.token)

        def work() -> None:
            ran = client.exec(neighbour, {"cmd": NEIGHBOUR_WORK})
            assert ran["exitCode"] == 0, ran

        return work

    def health_work(self) -> Callable[[], None]:
        client = Client(self.client.url, self.client.token)

        def work() -> None:
            began = monotonic()
            client.healthz()
            took = monotonic() - began
            assert took <= HEALTH_SECONDS, f"healthz took {took:.2f} s"

        return work

    def contain(self, attack) -> Report:
        neighbour = self.machine("neighbour")
        attacker = self.machine("attacker", attack.mem_mib, attack.vcpus)
        for n in range(self.crowd if attack.needs_crowd else 0):
            self.machine(f"spinner-{n}")
        self.begun = True
        first = attack.before(self, attacker, self.watch_seconds)
        spent = [self.spent(neighbour)]
        baseline = Loop(self.neighbour_work(neighbour))
        baseline.start()
        sleep(self.baseline_seconds)
        before = baseline.finish()
        spent.append(self.spent(neighbour))
        watch, health = Loop(self.neighbour_work(neighbour)), Loop(self.health_work())
        watch.start()
        health.start()
        began = monotonic()
        try:
            evidence = first | attack.strike(self, attacker, self.watch_seconds)
            sleep(max(0, self.watch_seconds - (monotonic() - began)))
        finally:
            watch.finish()
            health.finish()
            self.seen = before.failed + watch.failed + health.failed
        spent.append(self.spent(neighbour))
        seen, signs = host_signs(spent)
        after = None
        if attack.calm_after:
            calm = Loop(self.neighbour_work(neighbour))
            calm.start()
            sleep(self.baseline_seconds)
            after = calm.finish()
            self.seen += after.failed
        report = Report(evidence, numbers={
            "neighbour_runs": len(watch.took),
            "neighbour_p95_before_s": round(p95(before.took), 4),
            "neighbour_p95_during_s": round(p95(watch.took), 4),
        } | ({"neighbour_p95_after_s": round(p95(after.took), 4)} if after else {}) | {
            "neighbour_max_s": round(max(watch.took), 4),
            "healthz_max_s": round(max(health.took), 4),
        } | seen)  # fmt: skip
        report.problems += watch.failed + before.failed + health.failed
        report.problems += after.failed if after else []
        report.unproven = attack.unproven(evidence)
        slowed = neighbour_slowed(before.took, watch.took, after and after.took)
        if slowed and not report.unproven:
            said = f"the neighbour slowed: {report.numbers}"
            report.problems.append(f"{said}. {signs}." if signs else said)
        report.problems += self.host_problems(attacker, attack.ends_attacker)
        return report

    def host_problems(self, attacker: str, already_ended: bool) -> list[str]:
        try:
            ran = self.client.exec(self.machine("third"), {"cmd": "echo third"})
            if ran["stdout"] != "third\n":
                return [f"the third machine said {ran}"]
            if not already_ended:
                self.client.settle(self.client.act(attacker, "stop"), 60)
                if self.client.machine(attacker)["state"] != "stopped":
                    return ["the attacker did not stop"]
        except HostboxError as why:
            return [f"hostboxd refused: {why.error}"]
        return []

    def strike(self, attack, hold: int = 10) -> dict:
        attacker = self.machine("attacker", attack.mem_mib, attack.vcpus)
        return attack.before(self, attacker, hold) | attack.strike(self, attacker, hold)

    def clean(self) -> None:
        for name in self.made.values():
            try:
                self.client.settle(self.client.delete(name, confirm=name), 120)
            except HostboxError:
                pass
