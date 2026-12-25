"""The proxy joins a machine's network only once that guest's resolver is gone,
whichever call mends the egress: until then the engine's resolver answers the
proxy's address, asked backwards, with a name that holds the install's id."""

import asyncio
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from hostbox.egress import docker as egress
from hostbox.runtime import base
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, UID, DockerRuntime

pytestmark = pytest.mark.usefixtures("users_written")

T = "2026-01-01T00:00:00Z"
PROXY, OUT = f"{egress.NAME}-ours", egress.out_body("ours")["Name"]


def spec(x: str) -> base.InstanceSpec:
    hosts = base.ProxyOnly((f"{x}.example",))
    return base.InstanceSpec(f"i-{x}", f"m-{x}", "ours", "r", "sha256:b", 1, 256,
                             hosts, {}, False)  # fmt: skip


class Host:
    """Guests on their machine networks and a running proxy. A helper's wait holds
    while its guest has a gate, and `log` keeps in order each helper that ended
    well and each network the proxy joined."""

    def __init__(self, *running: str):
        self.guests, self.networks, self.log, self.gates = {}, {}, [], {}
        self.joined, self.failing, self.sends = {OUT: "o"}, set(), 0
        for x in running:
            self.add(x)

    def add(self, x: str, status: str = "running") -> None:
        labels = {INSTALL: "ours", INSTANCE: f"i-{x}", MACHINE: f"m-{x}"}
        self.guests[f"hostbox-m-{x}"] = {
            "Id": f"hostbox-m-{x}", "Name": f"/hostbox-m-{x}",
            "Config": {"Labels": labels | {UID: "201000"}},
            "HostConfig": {"NetworkMode": f"hostbox-m-{x}"},
            "State": {"Status": status, "StartedAt": T, "OOMKilled": False,
                      "ExitCode": 0},
        }  # fmt: skip
        labels[egress.HOSTS] = json.dumps([f"{x}.example"])
        net = egress.network_body(f"hostbox-m-{x}", len(self.networks), labels)
        self.networks[net["Name"]] = net | {"Id": net["Name"], "Created": T}

    def join(self, x: str) -> None:
        net = self.networks[f"hostbox-m-{x}"]
        self.joined[net["Name"]] = egress.placed(net)[0]

    async def request(self, method, path, body=None, **options):
        url = urlsplit(path)
        parts, end = url.path.strip("/").split("/"), url.path.split("/")[-1]
        if url.path in ("/containers/json", "/networks"):
            pairs = [x.partition("=") for x in json.loads(
                parse_qs(url.query)["filters"][0])["label"]]  # fmt: skip
            found = [{"Id": g["Id"], "State": g["State"]["Status"],
                      "Labels": g["Config"]["Labels"]} for g in self.guests.values()]
            if url.path == "/networks":
                found = list(self.networks.values())
            return 200, [x for x in found if all(
                k in x["Labels"] and (not eq or x["Labels"][k] == v)
                for k, eq, v in pairs)]  # fmt: skip
        name = parts[1] if len(parts) > 1 else ""
        guest = self.guests.get(name.removesuffix("-dns")) or next(
            (g for g in self.guests.values() if g["Id"] == name), None)  # fmt: skip
        if parts[0] == "networks":
            if end == "connect" and body["Container"] == "p":
                self.joined[name] = body["EndpointConfig"]["IPAMConfig"]["IPv4Address"]
                self.log.append(("join", name))
            if end == "disconnect" and body["Container"] == "p":
                self.joined.pop(name, None)
                self.log.append(("leave", name))
            if method == "DELETE":
                del self.networks[name]
            if method == "GET" and end == name:
                found = self.networks.get(name)
                return (200, found) if found else (404, {})
        elif name == PROXY and end == "json":
            joined = {n: {"IPAddress": a} for n, a in self.joined.items()}
            return 200, {"Id": "p", "State": {"Running": True, "StartedAt": T},
                         "Config": {"Image": egress.tag(), "User": "200003:200003"},
                         "NetworkSettings": {"Networks": joined}}  # fmt: skip
        elif name.endswith("-dns") and end == "wait":
            if guest["Id"] in self.gates:
                await self.gates[guest["Id"]].wait()
            if guest["Id"] in self.failing:
                return 200, {"StatusCode": 1}
            self.log.append(("walled", guest["Id"]))
            return 200, {"StatusCode": 0}
        elif guest and not name.endswith("-dns"):
            if method == "DELETE":
                del self.guests[name]
            elif end == "start":
                guest["State"]["Status"] = "running"
                self.log.append(("start", guest["Id"]))
            elif end == "json":
                return 200, guest
        elif parts[0] == "containers" and end == "json":
            return 404, {}
        if parts[0] == "images":
            return 200, {"Config": {"Volumes": None}}
        return 200, {"ExitCode": 0}

    def runtime(self) -> DockerRuntime:
        found = DockerRuntime("ours", Mock(request=self.request), allowed=dict)

        async def send():
            self.sends += 1

        found._send_policy = send
        return found

    def assert_ordered(self) -> None:
        for at, (kind, name) in enumerate(self.log):
            assert kind != "join" or ("walled", name) in self.log[:at], self.log

    def replace(self, x: str, id: str, status: str = "running") -> None:
        """Another container, or the same one started again: a new namespace."""
        guest = self.guests[f"hostbox-m-{x}"]
        guest["Id"], guest["State"]["StartedAt"] = id, "2026-01-01T00:00:09Z"
        guest["State"]["Status"] = status


CALLERS = {
    "launch": lambda found: found.ensure_instance(spec("a")),
    "listing": lambda found: found.list_instances(),
    "update": lambda found: found.update_egress("i-a", spec("a").network),
    "keeper": lambda found: found._egress(),  # what keep_policy runs at each start
    "removal": lambda found: found.destroy_instance("i-a"),
}


@pytest.mark.parametrize("caller", CALLERS)
def test_no_caller_joins_the_proxy_before_a_launched_guests_helper(caller):
    host = Host("a")
    host.join("a")

    async def run():
        found = host.runtime()
        host.add("b", status="created")
        gate = host.gates["hostbox-m-b"] = asyncio.Event()
        launch = asyncio.create_task(found.ensure_instance(spec("b")))
        while host.guests["hostbox-m-b"]["State"]["Status"] != "running":
            await asyncio.sleep(0)
        other = asyncio.create_task(CALLERS[caller](found))
        for _ in range(50):
            await asyncio.sleep(0)
        assert "hostbox-m-b" not in host.joined
        gate.set()
        await asyncio.gather(launch, other)

    asyncio.run(run())
    host.assert_ordered()
    removed = {"hostbox-m-a"} if caller == "removal" else set()
    assert set(host.joined) == {OUT, "hostbox-m-a", "hostbox-m-b"} - removed
    assert host.sends


def test_a_guest_not_started_yet_is_left_off_the_proxy():
    host = Host()
    host.add("a", status="created")
    asyncio.run(host.runtime().list_instances())
    assert set(host.joined) == {OUT} and host.sends


def test_a_restarted_hostboxd_keeps_each_join_and_sends_the_policy():
    host = Host(*"abc")
    for x in "abc":
        host.join(x)
    asyncio.run(host.runtime()._egress())  # before any listing ran a helper
    assert len(host.joined) == 4 and not host.log and host.sends


def test_a_replaced_proxy_joins_each_running_guest_once_its_helper_ran():
    """After an upgrade the new proxy is on no machine network, and a fresh hostboxd
    knows of no helper that ran: a listing runs each, then joins those that held."""
    host = Host(*"abc")
    host.failing.add("hostbox-m-b")
    found = host.runtime()
    asyncio.run(found._egress())
    assert set(host.joined) == {OUT}
    asyncio.run(found.list_instances())
    host.assert_ordered()
    assert set(host.joined) == {OUT, "hostbox-m-a", "hostbox-m-c"}
    assert "hostbox-m-b" not in host.guests  # a guest that keeps the resolver goes


@pytest.mark.parametrize("id,status", [("hostbox-m-a2", "running"),
                                       ("hostbox-m-a", "running"),
                                       ("hostbox-m-a2", "created")])  # fmt: skip
def test_only_the_current_guest_of_a_network_lets_the_proxy_join(id, status):
    """A guest's record is for its container and that container's start: a new
    container on the network, or the same one started again, has the resolver
    until its own helper runs, so the proxy leaves before and joins after."""
    host = Host("a")

    async def run():
        found = host.runtime()
        await found.list_instances()
        host.replace("a", id, status)
        before, gate = len(host.log), host.gates.setdefault(id, asyncio.Event())
        launch = asyncio.create_task(found.ensure_instance(spec("a")))  # forgets none
        for _ in range(100):
            await asyncio.sleep(0)
        host.joined.pop("hostbox-m-a", None)  # whether or not it left
        await found._egress()
        assert "hostbox-m-a" not in host.joined, host.log[before:]
        gate.set()
        await launch
        return host.log[before:]

    started = [("start", id)] if status == "created" else []
    assert asyncio.run(run()) == [("leave", "hostbox-m-a"), *started,
                                  ("walled", id), ("join", "hostbox-m-a")]  # fmt: skip


def test_one_stalled_helper_holds_up_no_other_guests_join():
    """A fresh hostboxd and a replaced proxy: each guest is joined as its own helper
    ends, within 1 s of the fake engine's time, while the first one's never does."""
    host = Host(*"abcdefgh")
    gate = host.gates["hostbox-m-a"] = asyncio.Event()

    async def run():
        found = host.runtime()
        listing = asyncio.create_task(found.list_instances())
        async with asyncio.timeout(1):
            while len(host.joined) < 8:
                await asyncio.sleep(0.01)
        assert "hostbox-m-a" not in host.joined
        gate.set()
        await listing

    asyncio.run(run())
    host.assert_ordered()
    assert len(host.joined) == 9
