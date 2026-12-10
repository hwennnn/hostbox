import asyncio
import ipaddress
from unittest.mock import Mock

import pytest

from hostbox.egress import docker as egress
from hostbox.egress.proxy import Proxy
from hostbox.runtime import base, docker
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, UID, DockerRuntime
from tests.runtime.proxy_stdin import attached

pytestmark = pytest.mark.usefixtures("users_written")

PROXY = f"{egress.NAME}-ours"
SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256,
    base.ProxyOnly(("pypi.org",)), {}, False,
)  # fmt: skip
LABELS = {INSTALL: "ours", INSTANCE: "i-a", MACHINE: "m-a", UID: "201000"}


GUEST = ("/containers/g", "/containers/hostbox-m-a")
T = {n: f"2026-01-01T00:00:0{n}Z" for n in range(4)}


class Engine:
    """A guest on its machine network, and the proxy."""

    def __init__(self, helper_fails=False, started=(T[1],), status="running"):
        self.helper_fails, self.calls, self.cold = helper_fails, [], False
        self.guest = {
            "Id": "g", "Name": "/hostbox-m-a", "Config": {"Labels": LABELS},
            "HostConfig": {"NetworkMode": "hostbox-m-a"},
            "State": {"Status": status, "Running": True, "StartedAt": T[0],
                      "OOMKilled": False, "ExitCode": 0},
        }  # fmt: skip
        self.started = list(started)
        self.network = {
            "Id": "n", "Name": "hostbox-m-a", "Created": T[0],
            "IPAM": {"Config": [{"Subnet": "10.201.0.0/29"}]},
            "Labels": LABELS | {egress.HOSTS: '["pypi.org"]'},
        }  # fmt: skip

    def proxy(self):
        at = self.started.pop(0) if len(self.started) > 1 else self.started[0]
        image = egress.tag()
        state = {"Running": True, "StartedAt": at}
        joined = {PROXY: {}, "hostbox-m-a": {"IPAddress": "10.201.0.2"}}
        config = {"Image": image, "User": "200003:200003"}
        return {"Id": "p", "Config": config, "State": state,
                "NetworkSettings": {"Networks": joined}}  # fmt: skip

    async def request(self, method, path, body=None, **options):
        self.calls.append((method, path))
        if "-dns" in path:
            await asyncio.sleep(0)
        if path == f"/images/{egress.tag()}/json" and self.cold:
            return 404, {"message": "No such image"}
        if path.startswith("/build?"):
            self.cold = self.cold == "unbuildable"
        if "-dns" in path and method == "POST" and self.cold:
            return 404, {"message": "No such image"}
        if method == "DELETE" and path.split("?")[0] in GUEST:
            self.guest = None
        if path == "/containers/hostbox-m-a/start":
            self.guest["State"]["Status"] = "running"
        if path == "/containers/hostbox-m-a/json":
            return (200, self.guest) if self.guest else (404, {"message": "gone"})
        if path == f"/containers/{PROXY}/json":
            return 200, self.proxy()
        if path.startswith("/containers/json"):
            return 200, [{"Id": "g", "Labels": LABELS}] if self.guest else []
        if path == "/containers/g/json":
            return (200, self.guest) if self.guest else (404, {"message": "gone"})
        if path.startswith("/networks?"):
            return 200, [self.network]
        if path.endswith("-dns/start") and self.helper_fails:
            raise base.RuntimeUnavailable("the engine went away")
        if path.endswith("-dns/wait"):
            return 200, {"StatusCode": 0}
        if path.startswith("/exec/"):
            return 200, {"ExitCode": 0}
        if path.startswith("/images/sha256%3A"):  # the guest's, declaring no volume
            return 200, {"Config": {"Volumes": None}}
        return 200, {}

    def helpers(self):
        return [
            p for m, p in self.calls if m == "POST" and "-dns" in p and "create" in p
        ]


def runtime(engine, sends=None):
    found = DockerRuntime("ours", Mock(request=engine.request))

    async def send():
        sends.append(True)

    if sends is not None:
        found._send_policy = send
    return found


def test_a_failed_resolver_helper_takes_the_guest_with_it():
    engine = Engine(helper_fails=True, status="created")
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime(engine, []).ensure_instance(SPEC))
    assert engine.guest is None


def test_a_guest_launched_on_an_engine_without_the_proxy_image_is_ready():
    """The resolver helper runs the proxy image, so the image is built first."""
    engine = Engine(status="created")
    engine.cold = True
    status = asyncio.run(runtime(engine, []).ensure_instance(SPEC))
    assert status.phase == "ready" and engine.guest is not None
    built = [i for i, (_, p) in enumerate(engine.calls) if p.startswith("/build?")]
    assert built and built[0] < engine.calls.index(("POST", engine.helpers()[0]))


def test_a_guest_is_not_started_while_the_proxy_image_cannot_be_built():
    engine = Engine(status="created")
    engine.cold = "unbuildable"
    with pytest.raises(base.RuntimeUnavailable, match="did not build"):
        asyncio.run(runtime(engine, []).ensure_instance(SPEC))
    assert engine.guest["State"]["Status"] == "created" and not engine.helpers()


def test_a_launch_asks_the_engine_for_the_proxy_image_once():
    engine = Engine(status="created")
    asyncio.run(runtime(engine, []).ensure_instance(SPEC))
    assert engine.calls.count(("GET", f"/images/{egress.tag()}/json")) == 1
    assert engine.helpers()


def test_a_running_guest_is_ready_only_after_its_resolver_is_taken():
    """A daemon that died between the start and the helper finds the guest running."""
    engine, sends = Engine(), []
    status = asyncio.run(runtime(engine, sends).ensure_instance(SPEC))
    assert status.phase == "ready"
    assert engine.helpers() and sends


class Joining(Engine):
    """The proxy is on the machine network only once it is connected to it."""

    def __init__(self):
        super().__init__(status="created")
        self.on = False

    def proxy(self):
        found = super().proxy()
        if not self.on:
            del found["NetworkSettings"]["Networks"]["hostbox-m-a"]
        return found

    async def request(self, method, path, body=None, **options):
        self.on = self.on or path == "/networks/hostbox-m-a/connect"
        return await super().request(method, path, body, **options)


def test_the_proxy_joins_a_launched_guests_network_only_after_its_helper():
    """While the guest has the engine's resolver, the resolver answers the proxy's
    name and address, which hold the install's id and the machine's."""
    engine, sends = Joining(), []
    asyncio.run(runtime(engine, sends).ensure_instance(SPEC))
    helper = engine.helpers()[0].split("name=")[1]
    steps = [("POST", "/containers/hostbox-m-a/start"),
             ("POST", f"/containers/{helper}/wait"),
             ("DELETE", f"/containers/{helper}?force=1"),
             ("POST", "/networks/hostbox-m-a/connect")]  # fmt: skip
    at = [len(engine.calls) - 1 - engine.calls[::-1].index(step) for step in steps]
    assert at == sorted(at) and engine.calls.count(steps[-1]) == 1
    assert sends


def test_the_reconciler_takes_the_resolver_from_a_guest_it_did_not_start():
    engine = Engine()
    listed = asyncio.run(runtime(engine, []).list_instances())
    assert [i.phase for i in listed] == ["ready"]
    assert engine.helpers()


def test_a_guest_whose_resolver_cannot_be_taken_is_not_listed_ready():
    engine = Engine(helper_fails=True)
    listed = asyncio.run(runtime(engine, []).list_instances())
    assert engine.guest is None
    assert [i.phase for i in listed] == ["exited"]


def test_a_guest_restarted_by_the_engine_loses_its_resolver_again():
    engine = Engine()
    found = runtime(engine, [])
    asyncio.run(found.list_instances())
    asyncio.run(found.list_instances())
    assert len(engine.helpers()) == 1
    engine.guest["State"]["StartedAt"] = T[2]
    asyncio.run(found.list_instances())
    assert len(engine.helpers()) == 2


def test_a_guest_with_no_bundle_is_not_ready_until_the_reconciler_writes_one():
    """A failed write, or a daemon that died before it, leaves a guest running."""
    engine, wrote = Engine(), []
    engine.guest["Config"]["Env"] = [f"SSL_CERT_FILE={docker.BUNDLE}"]
    found = runtime(engine, [])

    async def trust(inspected):
        wrote.append(inspected["State"]["StartedAt"])
        if len(wrote) <= 2:
            raise base.RuntimeUnavailable("bundle write failed")

    found._trust = trust
    with pytest.raises(base.RuntimeUnavailable, match="bundle"):
        asyncio.run(found.ensure_instance(SPEC))
    assert [i.phase for i in asyncio.run(found.list_instances())] == ["starting"]
    assert [i.phase for i in asyncio.run(found.list_instances())] == ["ready"]
    asyncio.run(found.list_instances())
    assert len(wrote) == 3
    engine.guest["State"]["StartedAt"] = T[2]
    assert [i.phase for i in asyncio.run(found.list_instances())] == ["ready"]
    assert wrote[-1] == T[2] and len(wrote) == 4


def test_the_reconciler_and_a_launch_run_one_helper_for_a_guest_between_them():
    engine = Engine()
    found = runtime(engine, [])

    async def both():
        await asyncio.gather(found.ensure_instance(SPEC), found.list_instances())

    asyncio.run(both())
    assert len(engine.helpers()) == 1


def sending(engine):
    found, sent = runtime(engine), []

    async def attach(container):
        sent.append(container)
        return attached(Proxy())

    found._attach = attach
    return found, sent


def test_a_proxy_that_restarts_during_a_send_is_sent_the_policy_again():
    engine = Engine(started=(T[1], T[2], T[2], T[2]))
    found, sent = sending(engine)
    asyncio.run(found._send_policy())
    assert len(sent) == 2
    assert found.sent[0] == T[2]


def test_the_reconciler_resends_to_a_proxy_that_restarted_after_the_last_send():
    engine = Engine(started=(T[2],))
    found, sent = sending(engine)
    found.sent = (T[1], found._policy([engine.network]))
    asyncio.run(found._egress())
    assert sent and found.sent[0] == T[2]


class Pool:
    """An engine that refuses a subnet overlapping one it already has."""

    def __init__(self, *subnets):
        self.networks = [{"IPAM": {"Config": [{"Subnet": s}]}} for s in subnets]
        self.asked = []

    async def request(self, method, path, body=None, **options):
        if path == "/networks":
            return 200, self.networks
        if path == "/networks/create":
            subnet = ipaddress.ip_network(body["IPAM"]["Config"][0]["Subnet"])
            self.asked.append(str(subnet))
            for network in self.networks:
                for config in network["IPAM"]["Config"]:
                    if subnet.overlaps(ipaddress.ip_network(config["Subnet"])):
                        raise base.RuntimeUnavailable("403 Pool overlaps")
            self.networks.append(body | {"Id": body["Name"], "Containers": {}})
            return 201, {"Id": body["Name"]}
        if path.startswith("/networks/"):
            name = path.removeprefix("/networks/")
            found = [n for n in self.networks if n.get("Name") == name]
            return (200, found[0]) if found else (404, {"message": "missing"})
        return 200, {}


def test_a_machine_network_is_made_beside_a_wider_network_in_the_range():
    pool = Pool("10.201.0.0/24")
    found = runtime(pool)

    async def proxy():
        return "p"

    found._ensure_proxy = proxy
    name, local, peer, _ = asyncio.run(found._ensure_network(SPEC))
    assert pool.asked == ["10.201.1.0/29"]
    assert (name, local, peer) == ("hostbox-m-a", "10.201.1.2", "10.201.1.3")
