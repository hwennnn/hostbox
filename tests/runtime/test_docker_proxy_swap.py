"""An upgrade that brings a new proxy image builds it, and runs each running guest's
resolver helper, while the old proxy still serves its policy, and only then swaps
the proxy, so the guests' egress stops for the swap alone."""

import asyncio

import pytest

from hostbox.egress import docker as egress
from hostbox.runtime import base
from tests.runtime.test_docker_egress_converge import PROXY, World

OLD = "hostbox-egress:old"


class Upgrade(World):
    """The older release's proxy runs on both machine networks, and this hostboxd
    has run no helper yet. `builds`: whether a build gives the image."""

    def __init__(self, builds: bool = True):
        super().__init__(OLD)
        self.joined["hostbox-m-b"]["p"] = egress.placed(self.networks["hostbox-m-b"])[0]
        self.builds, self.order, self.during = builds, [], []
        self.proxy["Id"], self.old = "old", self.proxy
        for name, inspected in self.inspected.items():
            inspected["Name"] = f"/{name}"

    async def request(self, method, path, body=None, **options):
        bare = path.split("?")[0]
        self.order.append(f"{method} {bare}")
        if "-dns" in path:  # a helper; whether the old proxy serves while it runs
            if bare.endswith("/start"):
                serving = self.proxy is self.old and self.old["State"]["Running"]
                self.during.append(serving)
            return (200, {"StatusCode": 0}) if bare.endswith("/wait") else (204, {})
        if method == "DELETE" and bare.removeprefix("/containers/") in ("old", "p"):
            if not self.proxy or bare != f"/containers/{self.proxy['Id']}":
                return 404, {}
            path = f"/containers/{PROXY}"
        if bare == "/build" and not self.builds:
            return 200, {}
        return await super().request(method, path, body, **options)

    def runtime(self):
        found = super().runtime()
        found.isolated, found.walled = {}, {}
        attach = found._attach

        async def noted(container):
            self.order.append("attach")
            return await attach(container)

        found._attach = noted
        return found


def test_an_upgrade_builds_and_runs_the_helpers_before_it_removes_the_old_proxy():
    world = Upgrade()
    asyncio.run(world.runtime()._egress())
    order, removed = world.order, world.order.index(f"DELETE /containers/{PROXY}")
    assert order.index("POST /build") < removed
    for name in ("g-a", "g-b"):
        assert order.index(f"POST /containers/{name}-dns/start") < removed
    assert world.during == [True, True]
    after = order[removed:]
    connects = [i for i, call in enumerate(after) if call.endswith("/connect")]
    assert after.count("attach") == 1 and len(connects) == 2
    assert max(connects) < after.index("attach")
    world.assert_converged()


def test_a_failed_build_leaves_the_old_proxy_serving_and_says_why():
    world = Upgrade(builds=False)
    with pytest.raises(base.RuntimeUnavailable, match="did not build"):
        asyncio.run(world.runtime()._egress())
    assert world.proxy["Config"]["Image"] == OLD and world.proxy["State"]["Running"]
    assert {n for n, c in world.joined.items() if "p" in c} >= {"hostbox-m-a",
                                                                 "hostbox-m-b"}
    assert not [call for call in world.order if call.startswith("DELETE")]


def test_a_change_of_hosts_the_old_proxy_cannot_take_removes_it():
    world = Upgrade(builds=False)
    found = world.runtime()
    found.allowed = lambda: {"m-a": [], "m-b": ["b.example"]}
    with pytest.raises(base.RuntimeUnavailable, match="did not build"):
        asyncio.run(found.update_egress("i-a", base.ProxyOnly((), ())))
    assert world.proxy is None and found.sent == (None, b"")
    assert not [c for c in world.order if c.startswith("DELETE /containers/g-")]


def test_a_failed_change_of_hosts_never_removes_a_proxy_a_swap_put_in_place():
    """The change's build fails, and its look at the proxy waits while another pass
    builds, swaps in this release's proxy, and sends it the policy."""
    world = Upgrade(builds=False)
    found = world.runtime()
    found.allowed = lambda: {"m-a": ["a.example"], "m-b": ["b.example"]}
    request, looked, go = found.engine.request, asyncio.Event(), asyncio.Event()

    async def paused(method, path, body=None, **options):
        said = await request(method, path, body, **options)
        cleanup = asyncio.current_task().get_name() == "change"
        if cleanup and "POST /build" in world.order and path.endswith(f"{PROXY}/json"):
            looked.set()
            await go.wait()
        return said

    found.engine.request = paused

    async def race():
        change = asyncio.create_task(
            found.update_egress("i-a", base.ProxyOnly((), ())), name="change"
        )
        async with asyncio.timeout(10):
            await looked.wait()
        world.builds = True
        found.unbuilt = (0.0, found.unbuilt[1])  # a pass after the failure's 10 s
        swap = asyncio.create_task(found._egress())
        for _ in range(500):  # the swap runs as far as it can while the look waits
            if swap.done():
                break
            await asyncio.sleep(0)
        go.set()
        with pytest.raises(base.RuntimeUnavailable, match="did not build"):
            await change
        await swap

    asyncio.run(race())
    world.assert_converged()
    assert found.sent[0] == world.held[0] == world.proxy["State"]["StartedAt"]
