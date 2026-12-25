"""A process the template starts with process 1, from the container's start, asks
the engine's resolver every 10 ms for an outside name and for the gateway's and the
proxy's addresses backwards, connects out, and tries the proxy, each kind on its own
ticks: across launches one at a time and two at once it never gets an answer, and each
kind probed every 15 ms or less at the median, from before the resolver was taken until
after the launch said ready. Its control leaves the resolver."""

import asyncio
import itertools
import os
import statistics
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from hostbox.runtime import base, uid_claims
from hostbox.runtime.docker import DockerRuntime

pytestmark = pytest.mark.docker
PROBE = Path(__file__).with_name("boot_probe.py")
DOCKERFILE = """FROM hostbox-template-base:latest
COPY boot_probe.py /etc/hostbox-probe.py
RUN echo '[ $$ = 1 ] && python3 /etc/hostbox-probe.py &' > /etc/hostbox-boot.sh
ENV BASH_ENV=/etc/hostbox-boot.sh
"""


def docker(*argv: str) -> str:
    done = subprocess.run(["docker", *argv], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture(scope="module")
def image(tmp_path_factory):
    if not docker("images", "-q", "hostbox-template-base:latest"):
        pytest.skip("no base: hostbox template build base")
    folder = tmp_path_factory.mktemp("probe")
    (folder / "Dockerfile").write_text(DOCKERFILE)
    (folder / "boot_probe.py").write_bytes(PROBE.read_bytes())
    digest = docker("build", "-q", "--label", "hostbox.test=probe", str(folder))
    yield digest
    docker("rmi", "--no-prune", digest)


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "uids")
    (tmp_path / "uids").mkdir()
    install = f"probe{os.urandom(4).hex()}"
    yield DockerRuntime(install)
    labelled = f"label=hostbox.install={install}"
    for kind in ("container", "network", "volume"):
        found = docker(kind, "ls", "-q", *["-a"] * (kind == "container"),
                       "--filter", labelled).split()  # fmt: skip
        if found:
            docker(kind, "rm", *["-f"] * (kind != "network"), *found)


async def launch(found: DockerRuntime, digest: str, n: int) -> tuple[int, str]:
    """When the launch said ready, and what the probe saw, once it is done. When the
    guest's helper ended is in `found.helped`."""
    machine = f"m-{found.install_id}-{n}"
    spec = base.InstanceSpec(
        f"i-{machine}", machine, found.install_id, "run-1", digest, 1, 256,
        base.ProxyOnly(("allowed.example",)), {}, False,
    )  # fmt: skip
    await found.ensure_disk(machine, 1, None)
    await found.ensure_instance(spec)
    ready, seen = time.time_ns(), ""
    for _ in range(100):
        await asyncio.sleep(0.1)
        cat = ["docker", "exec", f"hostbox-{machine}", "cat", "/run/probe.log"]
        seen = subprocess.run(cat, capture_output=True, text=True).stdout
        if seen.endswith("done\n"):
            break
    await found.destroy_instance(spec.instance_id)
    await found.remove_disk(machine)
    return ready, seen


def answers(runs: list[tuple[int, str]]) -> list[str]:
    """Every answer the resolver gave, connection out that opened, and reply of the
    proxy to the probe's CONNECT to a host it does not allow but a refusal, after
    asserting the probe ran from before each launch said ready."""
    found = []
    for ready, seen in runs:
        lines = [line.split() for line in seen.splitlines()[:-1]]
        assert seen.endswith("done\n") and int(lines[0][0]) < ready, seen[-300:]
        found += [" ".join(x) for x in lines if x[3] == "open"
                  or x[1] == "dns" and x[3].startswith("rcode=0_")
                  or x[1] == "proxy" and x[3].startswith("said=")
                  and x[3] not in ("said=", "said=HTTP/1.1_403_Forbidden")]  # fmt: skip
    return found


def cadence(ready: int, seen: str, helped: int) -> dict[str, float]:
    """Each kind's median interval between probe starts, in ms, after asserting it
    is at most 15 ms, that the kind probed before the helper ended and after the
    launch said ready, and that no two starts in between are more than 50 ms apart."""
    starts: dict[str, list[int]] = {}
    for x in (line.split() for line in seen.splitlines()[:-1]):
        starts.setdefault(f"{x[1]} {x[2]}", []).append(int(x[4]))
    medians = {}
    for kind, began in starts.items():
        began.sort()
        gaps = [(b - a, a) for a, b in itertools.pairwise(began)]
        medians[kind] = statistics.median(gap for gap, _ in gaps) / 1e6
        assert medians[kind] <= 15, (kind, medians[kind])
        assert began[0] < helped < ready < began[-1], (kind, began[0], helped, ready)
        window = max(gap for gap, at in gaps if at <= ready)
        assert window <= 50_000_000, (kind, window)
    assert len(starts) == 5, list(starts)
    return medians


def test_a_boot_time_process_never_hears_the_engines_resolver(runtime, image):
    helper, runtime.helped = runtime._deny_dns, {}

    async def deny_dns(guest: str, built: bool) -> None:
        await helper(guest, built)
        runtime.helped[guest] = time.time_ns()

    runtime._deny_dns = deny_dns

    async def run():
        serial = [await launch(runtime, image, n) for n in range(20)]
        paired = []
        for n in range(20, 40, 2):
            paired += await asyncio.gather(*(launch(runtime, image, n + i)
                                             for i in range(2)))  # fmt: skip
        return serial + paired

    runs = asyncio.run(run())
    assert answers(runs) == []
    helped = [runtime.helped[f"hostbox-m-{runtime.install_id}-{n}"] for n in range(40)]
    medians = [cadence(*run, end) for run, end in zip(runs, helped, strict=True)]
    lead = [end - min(int(x.split()[4]) for x in seen.splitlines()[:-1])
            for (_, seen), end in zip(runs, helped, strict=True)]  # fmt: skip
    print("probes before ready:", sum(
        int(line.split()[4]) < ready
        for ready, seen in runs for line in seen.splitlines()[:-1]))  # fmt: skip
    print("median interval, ms, of each kind in each launch: from",
          min(min(m.values()) for m in medians), "to",
          max(max(m.values()) for m in medians))  # fmt: skip
    print("first probe before the helper ended, ms, least:", min(lead) / 1e6)


def test_control_a_guest_that_keeps_the_resolver_hears_it(runtime, image):
    runtime._deny_dns = AsyncMock()
    runs = asyncio.run(launch(runtime, image, 0))
    assert [x for x in answers([runs]) if "in-addr.arpa" in x]
