"""Run benchmarks and record the environment behind each measurement."""

import asyncio
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter, sleep

from hostbox.bench.compare import Side, compare
from hostbox.bench.report import Sample, busy_note, percentiles, summarize
from hostbox.bench.scenarios import BURSTS, SCENARIOS, burst, running, warmed
from hostbox.bench.sides import Hostbox, Raw, clear, runtime_view
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import NAMES, dirs
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.docker_socket import Engine

SCENARIO_NAMES = (*SCENARIOS, "burst")
ON_FAKE = ("fake",)
FLOORED = "create-exec"
UP_SECONDS = 30
STORE = "SQLite WAL, synchronous FULL, exec records NORMAL"
COMMITS = 200
HERE = Path(__file__).parents[2]


class CannotMeasure(Exception):
    pass


def text(*argv: str) -> str:
    done = subprocess.run(argv, capture_output=True, text=True)
    return done.stdout.strip() if done.returncode == 0 else ""


def commit() -> str:
    dirty = "-dirty" if text("git", "status", "--porcelain") else ""
    return (text("git", "rev-parse", "--short", "HEAD") or "unknown") + dirty


def linux_facts(cpuinfo: str, detected: str) -> tuple[str, bool]:
    model = next(
        (x.split(":")[1].strip() for x in cpuinfo.splitlines() if "model name" in x),
        platform.machine(),
    )  # fmt: skip
    return model, bool(detected) or " hypervisor " in cpuinfo


def host_facts() -> dict:
    if platform.system() == "Darwin":
        model = text("sysctl", "-n", "machdep.cpu.brand_string")
        memory = int(text("sysctl", "-n", "hw.memsize"))
        virtual = text("sysctl", "-n", "kern.hv_vmm_present") == "1"
    else:
        detected = text("systemd-detect-virt")
        model, virtual = linux_facts(Path("/proc/cpuinfo").read_text(), detected)
        pages = os.sysconf("SC_PHYS_PAGES")
        memory = pages * os.sysconf("SC_PAGE_SIZE")
    return {
        "cpu_model": model, "cpus": os.cpu_count(), "memory_bytes": memory,
        "kernel": f"{platform.system()} {platform.release()}", "virtual": virtual,
        "arch": platform.machine(),
    }  # fmt: skip


def engine_facts() -> dict:
    info = asyncio.run(Engine().request("GET", "/info"))[1]
    return {
        "os": info["OperatingSystem"], "kernel": info["KernelVersion"],
        "cpus": info["NCPU"], "memory_bytes": info["MemTotal"],
        "containers_running": info["ContainersRunning"],
    }  # fmt: skip


def load() -> list[float]:
    return [round(x, 2) for x in os.getloadavg()]


def commit_cost(directory: Path) -> dict[str, float]:
    """A 3-row transaction on this disk, as the store commits one on the write path."""
    taken = []
    with TemporaryDirectory(dir=directory) as here:
        db = sqlite3.connect(Path(here) / "commit.sqlite3", isolation_level=None)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA synchronous = FULL")
        db.execute("CREATE TABLE rows (x)")
        for _ in range(COMMITS):
            began = perf_counter()
            db.execute("BEGIN IMMEDIATE")
            db.executemany("INSERT INTO rows VALUES (?)", [(1,), (2,), (3,)])
            db.execute("COMMIT")
            taken.append(round((perf_counter() - began) * 1000, 3))
        db.close()
    return percentiles(taken)


def line(scenario, samples, before: list, after: list, context: dict, **more) -> dict:
    summary = summarize(samples, floored=scenario == FLOORED)
    note = busy_note(before, after, context["host"]["cpus"])
    return {
        "scenario": scenario, "at": datetime.now(UTC).isoformat(timespec="seconds"),
        **context, "load_before": before, "load_after": after, **summary,
        "work_check": {
            "nonces_matched": sum(s.error is None for s in samples),
            "wrong": sum(s.error is not None for s in samples),
        },
        "notes": [note] if note else [], **more,
        "samples": [asdict(s) for s in samples],
    }  # fmt: skip


@contextmanager
def own_hostboxd(
    kind: str, checkout: Path | None = None, config: Path | None = None
) -> Iterator[tuple[Client, Path]]:
    """`python -m` imports from its working directory before anything installed."""
    python = str(checkout / ".venv/bin/python") if checkout else sys.executable
    with TemporaryDirectory(prefix="hostbox-bench-") as home:
        if config:
            shutil.copy(config, Path(home) / "config.toml")
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
        env |= dict.fromkeys(NAMES, home) | {"HOSTBOX_PORT": "0"}
        path = Path(home)
        with (path / "out.log").open("w") as log:
            daemon = subprocess.Popen(
                [python, "-m", "hostbox", "up", "--runtime", kind],
                cwd=checkout or HERE, env=env, stdout=log, stderr=log,
            )  # fmt: skip
        install_id = None
        try:
            client = listening(daemon, path)
            install_id = client.host()["installId"]
            yield client, path
        finally:
            daemon.terminate()
            daemon.wait(30)
            if kind == "docker" and install_id:
                asyncio.run(clear(DockerRuntime(install_id)))


def listening(daemon: subprocess.Popen, home: Path) -> Client:
    deadline = monotonic() + UP_SECONDS
    while monotonic() < deadline and daemon.poll() is None:
        try:
            url, token = (
                (home / "hostboxd.url").read_text(),
                (home / "token").read_text(),
            )
            client = Client(url, token)
            client.healthz()
            if token:
                return client
        except (FileNotFoundError, HostboxError):
            pass
        sleep(0.05)
    raise CannotMeasure(f"hostboxd did not start: {(home / 'out.log').read_text()}")


def context_of(client: Client, machine: dict, count: int, data: Path) -> dict:
    host = client.host()
    kind = host["runtime"]["kind"]
    engine = engine_facts() if kind == "docker" else None
    return {
        "commit": commit(), "host": host_facts(),
        "runtime": host["runtime"] | {"engine": engine},
        "template_digest": machine["template"]["digest"],
        "commit_ms": commit_cost(data),
        "settings": {
            "samples": count, "warmup": 1, "pool": host["pool"], "store": STORE,
        },
    }  # fmt: skip


def sides_for(scenario: str, hostbox: Hostbox, machine: dict, kind: str) -> list:
    if kind != "docker":
        if scenario == "raw":
            raise CannotMeasure(
                f"raw needs the docker runtime, and hostboxd runs {kind}"
            )
        return [hostbox]
    if scenario == "burst":
        return [hostbox]
    raw = Raw(machine)
    return [raw] if scenario == "raw" else [hostbox, raw]


def measure(
    client: Client, scenario: str, runs: int, count: int, asked: str | None,
    template: str | None = None, config: Path | None = None,
) -> Iterator[dict]:  # fmt: skip
    with ExitStack() as stack:
        data = dirs().data
        if scenario in ON_FAKE and asked not in (None, "fake"):
            raise CannotMeasure("the fake scenario runs on the fake runtime")
        if scenario in ON_FAKE or asked:
            mine = own_hostboxd(asked or "fake", config=config)
            client, data = stack.enter_context(mine)
        host = client.host()
        kind = host["runtime"]["kind"]
        if scenario == "resume" and not host["capabilities"]["suspend"]:
            raise CannotMeasure(
                f"resume needs a runtime that can suspend, and hostboxd runs {kind}"
            )
        if scenario in ON_FAKE and kind != "fake":
            raise CannotMeasure(f"hostboxd runs {kind}")
        hostbox = Hostbox(client, runtime_view(kind, host["installId"], data), template)
        failed: list[Sample] = []
        with running(hostbox, failed) as holder:
            machine = holder["machine"]
            context = context_of(client, machine, count, data)
            sides = sides_for(scenario, hostbox, machine, kind)
        stack.callback(close, sides)
        failed += warmed(sides)
        if scenario == "burst":
            for _ in range(runs):
                yield from bursts(hostbox, machine, kind, context, failed)
            return
        for _ in range(runs):
            before = load()
            samples = failed + SCENARIOS[scenario](sides, count)
            yield line(scenario, samples, before, load(), context)


def rounds_of(side: Hostbox, scenario: str, count: int) -> list[Sample]:
    return SCENARIOS[scenario]([side], count)


def compared(
    checkout: Path,
    kind: str,
    scenario: str,
    rounds: int,
    count: int,
    template: str | None = None,
    config: Path | None = None,
) -> dict[str, object]:
    """Base, head, base, head: a bad minute lands on both sides of neighbours."""
    mine = (
        own_hostboxd(kind, checkout.resolve(), config),
        own_hostboxd(kind, None, config),
    )
    with mine[0] as base, mine[1] as head:
        sides = [
            Hostbox(
                client, runtime_view(kind, client.host()["installId"], data), template
            )
            for client, data in (base, head)
        ]
        taken = {side: [] for side in sides}
        before = load()
        try:
            failed = {side: warmed([side]) for side in sides}
            for _ in range(0 if any(failed.values()) else rounds):
                for side in sides:
                    taken[side].append(rounds_of(side, scenario, count))
                if any(s.error for side in sides for s in taken[side][-1:][0]):
                    break
        finally:
            for side in sides:
                side.sweep()
    good, errors = [], []
    for side in sides:
        samples = failed[side] + [s for round in taken[side] for s in round]
        errors.append(sum(s.error is not None for s in samples))
        good.append([[s.ms for s in r if s.error is None] for r in taken[side]])
    verdict = compare(Side(good[0], errors[0]), Side(good[1], errors[1]))
    return verdict | {
        "scenario": scenario, "base": text("git", "-C", str(checkout), "rev-parse",
                                           "--short", "HEAD"),
        "head": commit(), "runtime": kind, "samples_a_round": count,
        "load_before": before, "load_after": load(),
        "base_rounds": good[0], "head_rounds": good[1],
    }  # fmt: skip


def raw_burst(machine: dict, n: int) -> tuple[list[Sample], float]:
    """One Raw a thread, because each owns its event loop."""
    sides = [Raw(machine) for _ in range(n)]
    try:
        return burst(sides)
    finally:
        close(sides)


def bursts(
    hostbox: Hostbox, machine: dict, kind: str, context: dict, failed: list[Sample]
) -> Iterator[dict]:
    for n in BURSTS:
        before = load()
        floor, raw_rate = raw_burst(machine, n) if kind == "docker" else ([], None)
        samples, rate = burst([hostbox] * n)
        taken = failed + floor + samples
        fixed = context | {"settings": context["settings"] | {"n": n, "samples": n}}
        more = {"rate_per_second": rate, "raw_rate_per_second": raw_rate}
        if any(s.error for s in taken):
            more = dict.fromkeys(more)
        yield line("burst", taken, before, load(), fixed, **more)


def close(sides: list) -> None:
    for side in sides:
        side.sweep()
        side.close()
