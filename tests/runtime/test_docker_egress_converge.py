"""A reconcile pass mends the whole egress, whichever step of setup failed before."""

import asyncio
import json
import os
from unittest.mock import Mock

import pytest

from hostbox.egress import docker as egress
from hostbox.runtime import base, uid_claims
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, DockerRuntime

PROXY, OUT = f"{egress.NAME}-ours", egress.out_body("ours")["Name"]
FIRST = "200003:200003"


def machine(name: str, index: int) -> dict:
    labels = {INSTALL: "ours", INSTANCE: f"i-{name}", MACHINE: f"m-{name}",
              egress.HOSTS: json.dumps([f"{name}.example"])}  # fmt: skip
    body = egress.network_body(f"hostbox-m-{name}", index, labels)
    return body | {"Id": body["Name"], "Created": "2026-01-01T00:00:00Z"}


class World:
    """An engine that keeps state: networks and who joined them, one proxy, the
    proxy's image, and the policy its process holds. Each request named in `fail`
    fails once."""

    def __init__(self, proxy: str | None, fail: str = ""):
        self.networks = {n["Name"]: n for n in (machine("a", 0), machine("b", 1))}
        self.networks["stray"] = {"Id": "stray", "Name": "stray", "Labels": {}}
        self.joined: dict[str, dict[str, str]] = {name: {} for name in self.networks}
        self.images, self.fail, self.failed, self.starts = set(), fail, False, 0
        self.proxy, self.held, self.calls, self.guests = None, None, [], []
        if proxy:
            self.images.add(proxy)
            running = {"Running": proxy != egress.tag(), "StartedAt": "0"}
            config = {"Image": proxy, "User": FIRST}
            self.proxy = {"Id": "p", "Config": config, "State": running}
            self.joined["hostbox-m-a"]["p"] = "10.201.0.5"
            self.joined["stray"]["p"] = "172.30.0.2"

    def inspect(self) -> dict:
        joined = {n: {"IPAddress": c["p"]} for n, c in self.joined.items() if "p" in c}
        return self.proxy | {"NetworkSettings": {"Networks": joined}}

    async def request(self, method, path, body=None, **options):
        self.calls.append(method)
        if not self.failed and self.fail and self.fail in f"{method} {path}":
            self.failed = True
            raise base.RuntimeUnavailable(f"injected: {method} {path}")
        bare = path.split("?")[0]
        if bare == "/containers/json":
            return 200, self.guests
        if bare == f"/containers/{PROXY}/json":
            return (200, self.inspect()) if self.proxy else (404, {})
        if method == "DELETE" and bare == f"/containers/{PROXY}":
            self.proxy = None
            for joined in self.joined.values():
                joined.pop("p", None)
            return 204, None
        if bare.startswith("/images/"):
            return (200, {}) if bare.split("/")[2] in self.images else (404, {})
        if bare == "/build":
            self.images.add(egress.tag())
            return 200, {}
        if bare == "/containers/create":
            if body["Image"] not in self.images:
                return 404, {}
            config = {"Image": body["Image"], "User": body["User"]}
            self.proxy = {"Id": "p", "Config": config,
                          "State": {"Running": False, "StartedAt": "0"}}  # fmt: skip
            self.joined.setdefault(body["HostConfig"]["NetworkMode"], {})["p"] = "o"
            return 201, {"Id": "p"}
        if bare == f"/containers/{PROXY}/start":
            self.starts += 1
            self.proxy["State"] = {"Running": True, "StartedAt": str(self.starts)}
            self.held = None
            return 204, None
        if bare == "/networks" and method == "GET":
            networks = self.networks.values()
            return 200, [n for n in networks if egress.HOSTS in n["Labels"]]
        if bare == "/networks/create":
            if body["Name"] in self.networks:
                return 409, {}
            self.networks[body["Name"]] = body | {"Id": body["Name"]}
            self.joined[body["Name"]] = {}
            return 201, {}
        if bare.startswith("/exec/"):
            return 200, {"ExitCode": 0}
        name = bare.removeprefix("/networks/").split("/")[0]
        if method == "GET":
            if name not in self.networks:
                return 404, {}
            return 200, self.networks[name] | {"Containers": self.joined[name]}
        if bare.endswith("/connect"):
            if body["Container"] in self.joined[name]:
                raise base.RuntimeUnavailable("403 endpoint exists")
            config = body.get("EndpointConfig", {}).get("IPAMConfig", {})
            self.joined[name][body["Container"]] = config.get("IPv4Address", "o")
            return 200, None
        if bare.endswith("/disconnect"):
            self.joined[name].pop(body["Container"])
            return 200, None
        raise AssertionError(f"unexpected {method} {path}")

    def runtime(self) -> DockerRuntime:
        found = DockerRuntime("ours", Mock(request=self.request))
        world = self

        async def start(container, argv, user, stdin=False):
            if not world.failed and world.fail == "exec":
                world.failed = True
                raise base.RuntimeUnavailable("injected: exec")
            reader, sent = asyncio.StreamReader(), []
            reader.feed_eof()
            started = world.proxy["State"]["StartedAt"]

            def eof():
                world.held = (started, json.loads(b"".join(sent)))

            return "e", reader, Mock(write=sent.append, write_eof=eof)

        found._start = start
        return found

    def assert_converged(self, user=FIRST):
        assert self.proxy["Config"] == {"Image": egress.tag(), "User": user}
        assert self.proxy["State"]["Running"]
        joined = {n: c["p"] for n, c in self.joined.items() if "p" in c}
        machines = [self.networks[f"hostbox-m-{name}"] for name in "ab"]
        assert joined == {OUT: "o"} | {n["Name"]: egress.placed(n)[0] for n in machines}
        assert self.held == (self.proxy["State"]["StartedAt"], egress.policy(machines))


STEPS = {
    "stale": ["DELETE /containers/hostbox-egress-ours", "/build",
              "POST /networks/create", "/containers/create", "hostbox-m-a/connect",
              "hostbox-m-b/connect", f"{PROXY}/start", "exec"],
    "current": ["stray/disconnect", "hostbox-m-a/disconnect", "hostbox-m-a/connect",
                "hostbox-m-b/connect", f"/networks/{OUT}/connect",
                f"{PROXY}/start", "exec"],
}  # fmt: skip


@pytest.mark.parametrize(
    ("proxy", "step"),
    [(p, step) for p, steps in STEPS.items() for step in steps],
)
def test_the_next_pass_converges_after_any_one_step_fails(proxy, step):
    image = "hostbox-egress:old" if proxy == "stale" else egress.tag()
    world = World(image, fail=step)
    if proxy == "current":
        world.networks[OUT] = {"Id": OUT, "Name": OUT, "Labels": {}}
        world.joined[OUT] = {}
    found = world.runtime()
    asyncio.run(found.list_instances())
    assert world.failed
    asyncio.run(found.list_instances())
    world.assert_converged()


def test_a_converged_egress_is_left_alone():
    world = World(None)
    found = world.runtime()
    asyncio.run(found.list_instances())
    world.assert_converged()
    held, world.calls = world.held, []
    asyncio.run(found.list_instances())
    assert set(world.calls) == {"GET"} and world.held is held


@pytest.mark.parametrize("held", ["both", "one"])
def test_the_last_machine_leaving_empties_the_policy(held):
    world = World(None)
    found = world.runtime()
    asyncio.run(found.list_instances())
    world.assert_converged()
    if held == "one":
        del world.networks["hostbox-m-a"]
        asyncio.run(found.list_instances())
    started = world.proxy["State"]["StartedAt"]
    for name in ("hostbox-m-a", "hostbox-m-b"):
        world.networks.pop(name, None)
    asyncio.run(found.list_instances())
    assert world.held == (started, [])
    world.calls = []
    asyncio.run(found.list_instances())
    assert set(world.calls) == {"GET"}


def test_the_next_pass_sends_the_hosts_a_machine_has_now():
    world = World(None)
    found = world.runtime()
    asyncio.run(found.list_instances())
    found.allowed = lambda: {"m-a": ["new.example"], "m-b": []}
    asyncio.run(found.list_instances())
    started = world.proxy["State"]["StartedAt"]
    hosts = {entry["machine"]: entry["hosts"] for entry in world.held[1]}
    assert (world.held[0], hosts) == (started, {"m-a": ["new.example"], "m-b": []})
    found.allowed = dict
    asyncio.run(found.list_instances())
    world.assert_converged()


@pytest.mark.parametrize("state", ["gone", "exited", "created", "running"])
def test_an_egress_update_mends_the_proxy_and_never_makes_or_starts_a_guest(state):
    world = World(None)
    if state != "gone":
        world.guests = [{"Id": "g", "State": state, "Labels": {INSTANCE: "i-a"}}]
    found = world.runtime()
    found.allowed = lambda: {"m-a": ["new.example"]}
    update = found.update_egress("i-a", base.ProxyOnly(("new.example",), ()))
    if state != "running":
        with pytest.raises(base.RuntimeUnavailable, match="i-a is not running"):
            asyncio.run(update)
        assert (world.calls, world.held) == (["GET"], None)
        return
    asyncio.run(update)
    hosts = {entry["machine"]: entry["hosts"] for entry in world.held[1]}
    assert hosts == {"m-a": ["new.example"], "m-b": ["b.example"]}


def test_an_egress_update_with_no_source_of_hosts_is_refused_and_sends_nothing():
    world = World(None)
    world.guests = [{"Id": "g", "State": "running", "Labels": {INSTANCE: "i-a"}}]
    update = world.runtime().update_egress("i-a", base.ProxyOnly(("new.example",)))
    with pytest.raises(base.Unsupported):
        asyncio.run(update)
    assert world.held is None


def test_the_proxy_runs_as_a_uid_its_install_claims_and_keeps(monkeypatch, tmp_path):
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "uids")
    (tmp_path / "uids").mkdir()
    os.symlink("another-install", tmp_path / "uids" / "200003")
    world = World(egress.tag())
    world.proxy["Config"]["User"] = "65534:65534"
    asyncio.run(world.runtime().list_instances())
    world.assert_converged("200004:200004")
    assert os.readlink(tmp_path / "uids" / "200004") == "ours/egress"
    world.calls = []
    asyncio.run(world.runtime().list_instances())
    assert "DELETE" not in world.calls
    world.assert_converged("200004:200004")
