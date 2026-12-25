import asyncio
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, DockerRuntime

pytestmark = pytest.mark.usefixtures("users_written")

T = {n: f"2026-01-01T00:00:0{n}Z" for n in range(4)}


class Engine:
    """Guests on their machine networks, and resolver helpers that succeed."""

    def __init__(self):
        self.guests: dict[str, dict] = {}
        self.helper_waits: asyncio.Event | None = None
        self.gone_unanswered: set[str] = set()

    def add(self, n: int, started: str = T[1]) -> None:
        labels = {INSTALL: "ours", INSTANCE: f"i-{n}", MACHINE: f"m-{n}"}
        self.guests[f"c{n}"] = {
            "Id": f"c{n}", "Name": f"/hostbox-m-{n}", "Config": {"Labels": labels},
            "HostConfig": {"NetworkMode": f"hostbox-m-{n}"},
            "State": {"Status": "running", "Running": True, "StartedAt": started,
                      "OOMKilled": False, "ExitCode": 0},
        }  # fmt: skip

    async def request(self, method, path, body=None, **options):
        route = urlsplit(path).path
        if route == "/containers/json":
            wanted = json.loads(parse_qs(urlsplit(path).query)["filters"][0])["label"]
            return 200, [
                {"Id": guest["Id"], "Labels": labels}
                for guest in self.guests.values()
                for labels in [guest["Config"]["Labels"]]
                if all(labeled(labels, label) for label in wanted)
            ]
        if route == "/networks" or route.startswith("/networks/"):
            return 200, []
        if route.endswith("-dns/wait"):
            if self.helper_waits is not None:
                await self.helper_waits.wait()
            return 200, {"StatusCode": 0}
        guest = route.removeprefix("/containers/").split("/")[0]
        if method == "DELETE" and guest in self.guests:
            del self.guests[guest]
        if route == f"/containers/{guest}/json":
            if guest.startswith("hostbox-egress"):
                return 404, {"message": "gone"}
            if guest in self.gone_unanswered and guest not in self.guests:
                self.gone_unanswered.discard(guest)
                raise RuntimeUnavailable("the engine did not answer")
            if guest not in self.guests:
                return 404, {"message": "gone"}
            return 200, self.guests[guest]
        return 200, {}


def labeled(labels: dict, label: str) -> bool:
    key, _, value = label.partition("=")
    return key in labels and (not value or labels[key] == value)


def runtime(engine):
    return DockerRuntime("ours", Mock(request=engine.request))


def test_a_thousand_destroyed_guests_leave_no_lock_and_no_record():
    engine = Engine()
    found = runtime(engine)
    for n in range(1000):
        engine.add(n)

    async def churn():
        listed = await found.list_instances()
        assert [i.phase for i in listed] == ["ready"] * 1000
        assert len(found.isolated) == 1000
        for n in range(1000):
            await found.destroy_instance(f"i-{n}")

    asyncio.run(churn())
    assert not engine.guests
    assert not found.isolated and not found.isolating


def test_a_restarted_guest_keeps_only_its_newest_start_time():
    engine = Engine()
    found = runtime(engine)
    engine.add(0)
    asyncio.run(found.list_instances())
    engine.guests["c0"]["State"]["StartedAt"] = T[2]
    asyncio.run(found.list_instances())
    assert found.isolated == {"c0": T[2]}


def test_a_destroy_leaves_the_lock_to_the_isolation_holding_it():
    engine = Engine()
    found = runtime(engine)
    engine.add(0)

    async def race():
        engine.helper_waits = asyncio.Event()
        isolating = asyncio.create_task(found.list_instances())
        while "c0" not in found.isolating:
            await asyncio.sleep(0)
        held = found.isolating["c0"]
        destroying = asyncio.create_task(found.destroy_instance("i-0"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert found.isolating.get("c0") is held
        engine.helper_waits.set()
        await asyncio.gather(isolating, destroying)

    asyncio.run(race())
    assert not engine.guests
    assert not found.isolated and not found.isolating


def test_a_destroy_whose_check_fails_after_removal_leaves_nothing_behind():
    engine = Engine()
    found = runtime(engine)
    engine.add(0)
    asyncio.run(found.list_instances())
    engine.gone_unanswered.add("c0")
    with pytest.raises(RuntimeUnavailable):
        asyncio.run(found.destroy_instance("i-0"))
    asyncio.run(found.destroy_instance("i-0"))
    assert not engine.guests
    assert not found.isolated and not found.isolating


def test_a_guest_removed_behind_hostbox_leaves_nothing_after_the_next_listing():
    engine = Engine()
    found = runtime(engine)
    engine.add(0)
    engine.add(1)
    asyncio.run(found.list_instances())
    del engine.guests["c0"]
    asyncio.run(found.list_instances())
    assert found.isolated == {"c1": T[1]} and set(found.isolating) == {"c1"}


def test_a_destroyed_guest_with_a_secret_leaves_no_trust_record():
    from unittest.mock import AsyncMock

    from hostbox.runtime.docker import BUNDLE, TRUST

    engine = Engine()
    found = runtime(engine)
    found._trust = AsyncMock()
    for n in range(10):
        engine.add(n)
        engine.guests[f"c{n}"]["Config"]["Env"] = [f"{TRUST[0]}={BUNDLE}"]

    async def churn():
        await found.list_instances()
        assert len(found.trusted) == 10 and found._trust.await_count == 10
        await found.list_instances()
        assert found._trust.await_count == 10
        for n in range(10):
            await found.destroy_instance(f"i-{n}")

    asyncio.run(churn())
    assert not found.trusted and not found.isolated and not found.isolating
