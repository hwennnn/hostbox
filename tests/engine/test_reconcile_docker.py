import asyncio
import json
import subprocess
from datetime import UTC, datetime

import pytest
import rig as rigging
from rig import Rig

from hostbox.domain import types as t
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.orphans import kill_orphans
from hostbox.runtime import base
from hostbox.runtime import docker as runtime_module
from hostbox.runtime.docker import ENV, DockerRuntime, create_body

pytestmark = pytest.mark.docker


def docker(*argv):
    done = subprocess.run(["docker", *argv], check=True, capture_output=True, text=True)
    return done.stdout.split()


def labelled(kind, install_id):
    return docker(*kind, "--filter", f"label=hostbox.install={install_id}")


CONTAINERS = ("ps", "-aq", "--filter", "label=hostbox.instance")
VOLUMES = ("volume", "ls", "-q")


@pytest.fixture
def rig(tmp_path, docker_runtimes, monkeypatch):
    def runtime_of(install_id):
        docker_runtimes.install_ids["ours"] = install_id
        return docker_runtimes("ours")

    made = Rig(tmp_path / "hostbox.sqlite3", suspend=False, runtime_of=runtime_of)
    monkeypatch.setitem(rigging.ROW, "template_digest", DockerRuntime.digest)
    return made


@pytest.fixture
def theirs(docker_runtimes):
    return docker_runtimes("theirs")


async def launch(runtime, machine="m-theirs", instance="i-theirs"):
    await runtime.ensure_disk(machine, 1, None)
    await runtime.ensure_instance(
        base.InstanceSpec(
            instance, machine, runtime.install_id, "r", DockerRuntime.digest, 1, 256,
            base.NoNetwork(), {}, False,
        )
    )  # fmt: skip


def test_foreign_install_is_left_alone_on_a_real_engine(rig, theirs):
    async def scenario():
        await launch(theirs)
        guests = labelled(CONTAINERS, theirs.install_id)
        disks = sorted(labelled(VOLUMES, theirs.install_id))
        assert guests and disks

        report = await rig.tick()
        await rig.reconciler.gc(disks=True, snapshots=True)
        await rig.tick()

        assert labelled(CONTAINERS, theirs.install_id) == guests
        assert sorted(labelled(VOLUMES, theirs.install_id)) == disks
        running = docker("ps", "-q", "--filter", f"id={guests[0]}")
        assert running == guests
        found = {(f["kind"], f["name"], f["installId"]) for f in report["foreign"]}
        assert ("instance", "hostbox-m-theirs", theirs.install_id) in found
        assert ("disk", "hostbox-disk-m-theirs", theirs.install_id) in found
        assert report["orphans"] == {"instances": [], "disks": [], "snapshots": []}

    asyncio.run(scenario())


def previous_layout(*arguments):
    body = create_body(*arguments)
    env = json.loads(body["Labels"].pop(ENV))
    return body | {"Env": [f"{name}={value}" for name, value in env.items()]}


def test_an_instance_from_the_previous_layout_works_after_an_upgrade(rig, monkeypatch):
    async def said(instance_id, argv, env):
        spec = base.ExecSpec(argv, "/", env, None, "agent", 60)
        return await rig.runtime.exec(instance_id, spec)

    async def scenario():
        with monkeypatch.context() as previous:
            previous.setitem(rigging.ROW, "env", {"KEPT": "by the container"})
            previous.setattr(runtime_module, "create_body", previous_layout)
            await rig.play(T.CREATE)
        (found,) = await rig.runtime.list_instances()
        (guest,) = labelled(CONTAINERS, rig.runtime.install_id)
        labels = docker("inspect", "--format", "{{json .Config.Labels}}", guest)
        assert ENV not in "".join(labels)

        echo = await said(found.instance_id, ["bash", "-c", 'echo "$KEPT"'], {})
        chunks = [data async for _, data in echo.output()]
        assert b"".join(chunks) == b"by the container\n"

        row = t.Exec(
            id="ex_old", machine_id="m_1", command="sleep 600", exit_code=None,
            timed_out=False, duration_ms=0, started_at=datetime.now(UTC),
        )  # fmt: skip
        with rig.store.records() as tx:
            tx.begin_exec(row)
        env = {base.EXEC_TOKEN: row.id}
        left = await said(found.instance_id, ["sleep", "600"], env)
        await asyncio.sleep(0.5)
        await kill_orphans(rig.store, rig.runtime, [row])
        assert (await left.wait()).exit_code == 137
        with rig.store.transaction() as tx:
            assert tx.open_execs() == []

    asyncio.run(scenario())


def test_killed_guest_is_lost_and_can_start_again(rig):
    async def scenario():
        await rig.play(T.CREATE)
        (guest,) = labelled(CONTAINERS, rig.runtime.install_id)
        docker("kill", guest)
        await rig.tick()
        machine = rig.machine()
        assert (machine.state, machine.last_error_code) == (
            S.STOPPED, Why.INSTANCE_LOST,
        )  # fmt: skip
        assert rig.slots() == [] and labelled(CONTAINERS, rig.runtime.install_id) == []
        await rig.play(T.START)
        assert rig.machine().state is S.RUNNING

    asyncio.run(scenario())


def test_removed_guest_keeps_its_disk(rig):
    async def scenario():
        await rig.play(T.CREATE)
        rig.runtime.lose_every_instance()
        await rig.tick()
        assert rig.machine().last_error_code is Why.INSTANCE_LOST
        assert [d.machine_id for d in await rig.runtime.list_disks()] == ["m_1"]

    asyncio.run(scenario())


def test_orphan_is_destroyed_and_its_disk_stays_until_gc(rig):
    async def scenario():
        await launch(rig.runtime, "m-gone", "i-gone")
        report = await rig.tick()
        assert report["orphans"]["instances"] == ["i-gone"]
        assert report["orphans"]["disks"] == ["m-gone"]
        assert labelled(CONTAINERS, rig.runtime.install_id) == []
        assert labelled(VOLUMES, rig.runtime.install_id)

        answer = await rig.reconciler.gc(disks=False, snapshots=False)
        assert answer["orphans"]["disks"] == ["m-gone"]
        assert labelled(VOLUMES, rig.runtime.install_id)
        await rig.reconciler.gc(disks=True, snapshots=False)
        assert labelled(VOLUMES, rig.runtime.install_id) == []

    asyncio.run(scenario())


def test_a_stopped_machine_stays_stopped_with_its_disk(rig):
    async def scenario():
        await rig.play(T.CREATE, want=Want.STOPPED)
        before = rig.machine()
        assert (await rig.tick())["repairs"] == []
        assert rig.machine() == before

    asyncio.run(scenario())
