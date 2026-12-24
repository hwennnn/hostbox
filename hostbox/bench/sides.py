"""Run equivalent workloads through hostbox and the underlying runtime."""

import asyncio
import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime

ONE_COMMAND_SECONDS = 60
SETTLE_SECONDS = 300
HOME = "/data/home"


class WrongWork(Exception):
    pass


class Clock:
    def __init__(self) -> None:
        self.began = self.last = perf_counter()
        self.phases: dict[str, float] = {}
        self.total: float | None = None
        self.steps: list = []  # the runtime's, as its operation says
        self.image_bytes: int | None = None

    def mark(self, name: str) -> None:
        now = perf_counter()
        self.phases[name] = round((now - self.last) * 1000, 3)
        self.last = now

    def restart(self) -> None:
        """The phases marked so far stay, and the total leaves them out."""
        self.began = self.last = perf_counter()

    def finish(self) -> None:
        self.total = round((perf_counter() - self.began) * 1000, 3)


def check(exit_code: int, stdout: str, nonce: str) -> None:
    if exit_code != 0 or stdout.strip() != nonce:
        raise WrongWork(f"exit {exit_code}, said {stdout[:80]!r}, wanted {nonce}")


def runtime_view(kind: str, install_id: str, data) -> Callable[[], base.Runtime]:
    """The runtime's own list, read beside hostboxd and never written."""
    if kind == "docker":
        docker = DockerRuntime(install_id)
        return lambda: docker
    if kind == "firecracker":
        return lambda: Folders(data / "installs" / install_id)
    caps = Capabilities(True, False, False, False, 0)
    return lambda: FakeRuntime(caps, install_id, state_dir=data / "fake")


class Folders:
    """The Firecracker runtime's disks and instance records, read and never written:
    starting the runtime claims uids and wires namespaces."""

    def __init__(self, install: Path) -> None:
        self.install = install

    async def list_instances(self) -> list[base.InstanceStatus]:
        records = self.install.glob("instances/*.json")
        found, now = [r for p in records if (r := _record(p))], datetime.now(UTC)
        return [base.InstanceStatus(r["instance_id"], r["machine_id"], "ready", None,
                                    now) for r in found]  # fmt: skip

    async def list_disks(self) -> list[base.DiskInfo]:
        return [base.DiskInfo(p.stem, 0) for p in self.install.glob("disks/*.ext4")]

    async def list_images(self) -> list[base.ImageInfo]:
        found = []
        for image in self.install.glob("images/[!.]*"):
            if image.is_symlink():
                continue
            with suppress(FileNotFoundError):
                size = sum(file.lstat().st_blocks * 512 for file in image.iterdir())
                found.append(base.ImageInfo(image.name, "", size))
        return found


def _record(path: Path) -> dict | None:
    """None for a record its runtime removed since the listing."""
    with suppress(FileNotFoundError):
        return json.loads(path.read_bytes())
    return None


async def held_by(runtime: base.Runtime, machine_id: str) -> int:
    instances = await runtime.list_instances()
    disks = await runtime.list_disks()
    return sum(item.machine_id == machine_id for item in (*instances, *disks))


async def image_of(runtime: base.Runtime, machine_id: str) -> int:
    images = await runtime.list_images()
    sizes = [image.size_bytes for image in images if image.machine_id == machine_id]
    if not sizes:
        raise WrongWork(f"the runtime lists no memory image of {machine_id}")
    return sizes[0]


async def clear(runtime: base.Runtime) -> None:
    for instance in await runtime.list_instances():
        await runtime.destroy_instance(instance.instance_id, 0)
    for disk in await runtime.list_disks():
        await runtime.remove_disk(disk.machine_id)


class Hostbox:
    name = "hostbox"

    def __init__(
        self, client: Client, view: Callable[[], base.Runtime],
        template: str | None = None,
    ) -> None:  # fmt: skip
        self.client, self.view, self.template = client, view, template
        self.prefix = f"bench-{uuid4().hex[:8]}"
        self.digest = None

    def settled(self, answer: dict, clock: Clock | None = None) -> dict:
        wait = "machineId" in answer
        final = self.client.wait(answer, SETTLE_SECONDS) if wait else answer
        if clock:
            clock.steps += final.get("steps") or []
        final = final.get("machine", final)
        if "machineId" in final and final["state"] in ("queued", "running"):
            said = f"{final['type']} still {final['state']} after {SETTLE_SECONDS} s"
            raise WrongWork(said)
        return final

    def create(self, clock: Clock, nonce: str) -> dict:
        body = {"name": f"{self.prefix}-{nonce}"}
        if self.template:
            body["templateId"] = self.template
        answer = self.client.create(body)
        clock.mark("accept")
        machine = self.settled(answer, clock)
        clock.mark("converge")
        digest = machine["template"]["digest"]
        self.digest = self.digest or digest
        if digest != self.digest:
            raise WrongWork(f"the template changed: {self.digest} to {digest}")
        return machine

    def start(self, machine: dict, clock: Clock, action: str = "start") -> dict:
        answer = self.client.act(machine["id"], action)
        clock.mark("accept")
        machine = self.settled(answer, clock)
        clock.mark("converge")
        return machine

    def suspend(self, machine: dict) -> int:
        """The memory image's size, as the runtime lists it."""
        self.settled(self.client.act(machine["id"], "suspend"))
        return asyncio.run(image_of(self.view(), machine["id"]))

    def resume(self, machine: dict, clock: Clock) -> dict:
        answer = self.client.act(machine["id"], "resume")
        clock.mark("accept")
        if "machineId" not in answer:
            said = (
                f"{machine['id']} was already running: the resume was not this sample's"
            )
            raise WrongWork(said)
        machine = self.settled(answer, clock)
        clock.mark("converge")
        if not machine["runtime"]["processesPreserved"]:
            raise WrongWork(f"{machine['id']} started fresh: no memory came back")
        return machine

    def stop(self, machine: dict) -> None:
        body = {"timeoutSeconds": 0}
        self.settled(self.client.act(machine["id"], "stop", body))

    def run(self, machine: dict, nonce: str) -> None:
        said = self.client.exec(machine["id"], {"argv": ["echo", nonce]})
        check(said["exitCode"], said["stdout"], nonce)

    def delete(self, machine: dict) -> None:
        self.settled(self.client.delete(machine["id"], machine["id"]))

    def left(self, machine: dict) -> int:
        return asyncio.run(held_by(self.view(), machine["id"]))

    def sweep(self) -> None:
        for machine in self.client.machines():
            if machine["name"].startswith(self.prefix):
                with suppress(HostboxError, WrongWork):
                    self.delete(machine)

    def close(self) -> None:
        pass


class Raw:
    """The calls the converger makes, made directly: no API, no database, no loop."""

    name = "raw"

    def __init__(self, machine: dict) -> None:
        self.install_id = f"bench-{uuid4().hex}"
        self.runtime = DockerRuntime(self.install_id)
        self.spec, self.digest = machine["spec"], machine["template"]["digest"]
        self.runner = asyncio.Runner()

    def _spec(self, machine_id: str) -> base.InstanceSpec:
        return base.InstanceSpec(
            f"i_{uuid4().hex[:26]}", machine_id, self.install_id,
            datetime.now(UTC).isoformat(), self.digest, self.spec["vcpus"],
            self.spec["memMiB"], base.NoNetwork(), {}, restore=False,
        )  # fmt: skip

    def _launch(self, spec: base.InstanceSpec) -> base.InstanceSpec:
        status = self.runner.run(self.runtime.ensure_instance(spec))
        if status.phase != "ready":
            raise WrongWork(f"{spec.instance_id} is {status.phase}")
        return spec

    def create(self, clock: Clock, nonce: str) -> base.InstanceSpec:
        spec = self._spec(f"m_{nonce[:26]}")
        size = self.spec["persistentDiskGiB"]
        self.runner.run(self.runtime.ensure_disk(spec.machine_id, size, None))
        clock.mark("disk")
        self._launch(spec)
        clock.mark("launch")
        return spec

    def start(self, spec: base.InstanceSpec, clock: Clock) -> base.InstanceSpec:
        spec = self._launch(replace(spec, instance_id=f"i_{uuid4().hex[:26]}"))
        clock.mark("launch")
        return spec

    def stop(self, spec: base.InstanceSpec) -> None:
        self.runner.run(self.runtime.destroy_instance(spec.instance_id, 0))

    def run(self, spec: base.InstanceSpec, nonce: str) -> None:
        command = base.ExecSpec(
            ["echo", nonce], HOME, {}, None, "agent", ONE_COMMAND_SECONDS
        )

        async def once() -> tuple[int, str]:
            handle = await self.runtime.exec(spec.instance_id, command)
            parts = [data async for stream, data in handle.output()
                     if stream == "stdout"]  # fmt: skip
            status = await handle.wait()
            return status.exit_code, b"".join(parts).decode()

        check(*self.runner.run(once()), nonce)

    def delete(self, spec: base.InstanceSpec) -> None:
        self.stop(spec)
        self.runner.run(self.runtime.remove_disk(spec.machine_id))

    def left(self, spec: base.InstanceSpec) -> int:
        return self.runner.run(held_by(self.runtime, spec.machine_id))

    def sweep(self) -> None:
        self.runner.run(clear(self.runtime))

    def close(self) -> None:
        self.runner.close()
