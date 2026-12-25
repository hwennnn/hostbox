"""A proxy image that cannot be built leaves running guests running, listed as
`starting` and with no egress, until a pass builds it. Only a guest whose helper ran
and kept the engine's resolver is removed."""

import asyncio
import logging
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.domain.types import MachineState as S
from hostbox.engine.reconciler import Reconciler
from hostbox.runtime import base, docker
from tests.runtime.test_docker_egress_converge import World, listed_behind

pytestmark = pytest.mark.usefixtures("users_written")


class Restarted(World):
    """This hostboxd has run no helper, and the engine has no proxy and no proxy
    image. `builds`: whether a build gives the image; `kept`: guests whose helper
    fails to take the resolver."""

    def __init__(self):
        super().__init__(None)
        self.builds, self.kept, self.order = False, set(), []
        for name, inspected in self.inspected.items():
            inspected["Name"] = f"/{name}"

    async def request(self, method, path, body=None, **options):
        bare = path.split("?")[0]
        self.order.append(f"{method} {bare}")
        if "-dns" in bare:
            failed = bare.split("/")[2].removesuffix("-dns") in self.kept
            return (200, {"StatusCode": int(failed)}) if bare.endswith("/wait") else (
                204, {})  # fmt: skip
        if bare == "/build" and not self.builds:
            return 200, {}
        if method == "DELETE" and bare.removeprefix("/containers/") in self.inspected:
            del self.inspected[bare.split("/")[2]]
            self.guests = [g for g in self.guests if g["Id"] in self.inspected]
            return 204, None
        return await super().request(method, path, body, **options)

    def runtime(self):
        found = super().runtime()
        found.isolated, found.walled = {}, {}
        return found

    def phases(self, listed) -> dict[str, str]:
        return {status.instance_id: status.phase for status in listed}


def test_a_failed_build_keeps_the_guests_running_with_no_egress(caplog):
    world = Restarted()
    found = world.runtime()
    with caplog.at_level(logging.WARNING):
        listed = asyncio.run(listed_behind(found))
    assert world.phases(listed) == {"i-a": "starting", "i-b": "starting"}
    assert not [call for call in world.order if call.startswith("DELETE /containers/g")]
    assert world.proxy is None and not [c for c in world.order if "-dns" in c]
    assert [r.message for r in caplog.records if "did not build" in r.message] == [
        f"the proxy image {docker.egress.tag()} did not build: the allowlist machines"
        " keep running with no egress until a later pass builds it"
    ]
    asyncio.run(listed_behind(found))  # within the 10 seconds
    assert world.order.count("POST /build") == 1
    caplog.clear()
    found.unbuilt = (0.0, found.unbuilt[1])  # as 10 seconds on
    listed = asyncio.run(listed_behind(found))
    assert world.order.count("POST /build") == 2 and "did not build" not in caplog.text
    assert world.phases(listed) == {"i-a": "starting", "i-b": "starting"}
    found.unbuilt = (0.0, found.unbuilt[1])
    world.builds = True
    asyncio.run(listed_behind(found))
    listed = asyncio.run(found.list_instances())
    assert world.phases(listed) == {"i-a": "ready", "i-b": "ready"}
    world.assert_converged()


async def nothing():
    return
    yield


def running(found) -> Reconciler:
    """A reconciler whose store holds both machines running, on these guests."""
    reconciler = Reconciler(Mock(), found, Mock())
    machines = [SimpleNamespace(id=f"m-{x}", instance_id=f"i-{x}", state=S.RUNNING,
                                last_error_code=None) for x in "ab"]  # fmt: skip
    reconciler._read = lambda: SimpleNamespace(machines={m.id: m for m in machines})
    return reconciler


def test_a_build_the_engine_refuses_keeps_the_guests(caplog):
    world = Restarted()
    found = world.runtime()
    found.destroy_instance = Mock()

    async def refused(method, path, body=None, **options):
        if method == "POST" and path.startswith("/build?"):
            world.order.append("POST /build")
            raise base.RuntimeUnavailable("the engine answered 500")
        return await world.request(method, path, body, **options)

    async def repaired() -> list:
        listed = await listed_behind(found)
        assert world.phases(listed) == {"i-a": "starting", "i-b": "starting"}
        disks = [SimpleNamespace(machine_id=f"m-{x}", complete=True) for x in "ab"]
        seen = SimpleNamespace(instances=listed, disks=disks, images=[])
        reconciler = running(found)
        machines = reconciler._read().machines.values()
        return [await reconciler._repair(m, seen) for m in machines]

    found.engine = Mock(request=refused)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(repaired()) == [None, None]
    assert not {"DELETE /containers/g-a", "DELETE /containers/g-b"} & {*world.order}
    assert not found.destroy_instance.called and world.order.count("POST /build") == 1
    assert [r.message for r in caplog.records] == [
        docker.UNBUILT.format(f"the proxy image {docker.egress.tag()} did not build")
    ]


def test_a_held_build_holds_back_no_lease():
    world = Restarted()
    found, held, renewed = world.runtime(), asyncio.Event(), []

    async def slow(method, path, body=None, **options):
        if method == "POST" and path.startswith("/build?"):
            await held.wait()  # longer than the passes below, each under 1 s
        return await world.request(method, path, body, **options)

    async def renew(instance_id, spec):
        renewed.append(instance_id)
        done = AsyncMock(return_value=SimpleNamespace(exit_code=0))
        return SimpleNamespace(output=nothing, wait=done)

    async def passes() -> list:
        for _ in range(3):
            async with asyncio.timeout(1):
                await reconciler._renew_leases()
        assert renewed == ["i-a", "i-b"] * 3
        assert world.order.count("POST /build") == 0  # one, still held
        held.set()
        await found.rebuild
        return await found.list_instances()

    found.engine, found.exec, world.builds = Mock(request=slow), renew, True
    reconciler = running(found)
    assert world.phases(asyncio.run(passes())) == {"i-a": "ready", "i-b": "ready"}
    assert not {"DELETE /containers/g-a", "DELETE /containers/g-b"} & {*world.order}


def test_a_guest_that_kept_the_resolver_is_still_removed():
    world = Restarted()
    world.builds, world.kept = True, {"g-b"}
    found = world.runtime()
    asyncio.run(listed_behind(found))
    listed = asyncio.run(found.list_instances())
    assert "DELETE /containers/g-b" in world.order
    assert "DELETE /containers/g-a" not in world.order
    assert world.phases(listed) == {"i-a": "ready", "i-b": "exited"}


def test_the_policy_keeper_tries_the_build_without_saying_it_again(caplog):
    world = Restarted()
    found = world.runtime()

    async def events(method, path, body=None, stream=False, **options):
        if stream:  # a connection the engine ends at once, so the keeper loops
            (ended := asyncio.StreamReader()).feed_eof()
            return ended, Mock()
        return await world.request(method, path, body, **options)

    found.engine = Mock(request=events)

    async def kept() -> None:
        keeper = asyncio.create_task(found.keep_policy(again=0.01))
        await asyncio.sleep(0.2)
        keeper.cancel()

    with caplog.at_level(logging.WARNING):
        asyncio.run(kept())
    assert world.order.count("POST /build") == 1
    assert [r.message for r in caplog.records] == [
        docker.UNBUILT.format(f"the proxy image {docker.egress.tag()} did not build")
    ]


@pytest.mark.parametrize("gone", ["removed", "stale"])
def test_no_lock_a_listing_waits_on_is_held_through_a_build(gone):
    """After a policy went out, the proxy and its image go (`removed`), or the proxy
    runs an older image whose tag is gone (`stale`): the build runs behind the lock,
    so a listing and the leases it renews go on while it is held."""
    world = World(None)
    world.images.add(docker.egress.tag())
    found, held, building, renewed = world.runtime(), asyncio.Event(), [], []
    asyncio.run(found._egress())
    assert found.sent[0] is not None
    if gone == "removed":
        asyncio.run(world.request("DELETE", f"/containers/{found.proxy}"))
    else:
        world.proxy["Config"]["Image"] = "hostbox-egress:older"
    world.images = {"hostbox-egress:older", docker.egress.base()}

    async def slow(method, path, body=None, **options):
        if method == "POST" and path.startswith("/build?"):
            building.append(found.sending.locked())
            await held.wait()
        return await world.request(method, path, body, **options)

    async def renew(instance_id, spec):
        renewed.append(instance_id)
        done = AsyncMock(return_value=SimpleNamespace(exit_code=0))
        return SimpleNamespace(output=nothing, wait=done)

    async def passes() -> None:
        keeper = asyncio.create_task(found._egress())
        await asyncio.sleep(0.05)
        for _ in range(3):
            async with asyncio.timeout(1):
                await reconciler._renew_leases()
        assert renewed == ["i-a", "i-b"] * 3 and building == [False]
        with suppress(base.RuntimeUnavailable):
            await keeper
        held.set()
        await found.rebuild
        await found._egress()

    found.engine, found.exec = Mock(request=slow), renew
    reconciler = running(found)
    asyncio.run(passes())
    world.assert_converged()
