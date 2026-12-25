import asyncio
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hostbox.domain.types import Budget
from hostbox.egress import proxy
from hostbox.engine.converger import Converger
from hostbox.engine.reconciler import Reconciler
from hostbox.host.units import GUEST_INTERFACES
from hostbox.runtime import base, uid_claims
from hostbox.runtime import firecracker as fc
from hostbox.runtime import microvm_net as net
from hostbox.store.store import Store

SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
)
PROXIED = replace(SPEC, network=base.ProxyOnly(("pypi.org",)))
ROOMY = Budget(max_instances=8, mem_budget_mib=8192, vcpu_budget=8)
ON_HOST = ["nsenter", "--mount=/proc/1/ns/mnt", "--"]
BIND = [*ON_HOST, "mount", "--no-canonicalize", "--bind"]
DROP_PROXY = [*ON_HOST, "ip", "netns", "delete", "hostbox-egress-ours"]


def test_a_guest_boots_with_its_address_and_no_gateway():
    assert net.boot_arg(0) == "ip=10.201.0.3:::255.255.255.248::eth0:off"
    assert net.boot_arg(2) == "ip=10.201.0.19:::255.255.255.248::eth0:off"


def test_a_guest_is_told_the_proxy_at_2():
    told = net.proxy_env(1)
    assert set(told) == set(base.PROXY_SET)
    assert set(told.values()) == {"http://10.201.0.10:3128"}


def test_the_route_out_takes_the_highest_29_no_host_address_holds():
    assert net.route_out([]) == 8191
    assert net.route_out(["10.201.255.249/29", "192.168.1.4/24"]) == 8190
    assert net.route_out(["10.201.255.0/24"]) == 8159
    assert net.route_out([]) not in net.GUESTS
    with pytest.raises(base.RuntimeUnavailable):
        net.route_out(["10.201.0.0/16"])


def test_the_route_out_carries_the_firewall_tables_prefix():
    link = net.out_link("an-install-id")
    assert link.startswith(GUEST_INTERFACES.rstrip("*")) and len(link) <= 15
    assert link != net.out_link("another")


def test_the_proxy_namespace_forwards_nothing_and_sends_only_as_the_proxy():
    table = net.table(201003)
    chains = dict(
        (part.split("{")[0].strip(), part)
        for part in table.split("chain ")[1:]
    )
    assert "policy drop;" in chains["forward"]
    assert chains["forward"].count("\n") == 3
    assert "policy drop;" in chains["output"]
    assert 'oifname "out" meta skuid 201003 accept' in chains["output"]
    assert "policy drop;" in chains["input"]
    assert 'iifname "hb*" tcp dport 3128 accept' in chains["input"]
    assert "fib saddr . iif oif missing drop" in chains["prerouting"]
    assert table.startswith("table inet hostbox {}\ndelete table inet hostbox\n")


def test_a_machine_is_wired_to_the_proxy_namespace_with_no_bridge():
    steps = net.joined("ours", 200003, 1)
    words = [word for step in steps for word in step]
    assert "bridge" not in words and "master" not in words
    assert ["ip", "-n", "hostbox-200003", "tuntap", "add", "tap0", "mode", "tap",
            "user", "200003", "group", "200003"] in steps  # fmt: skip
    assert ["ip", "-n", "hostbox-200003", "link", "add", "veth0", "type", "veth",
            "peer", "name", "hb200003", "address", "02:68:62:00:00:01",
            "netns", "hostbox-egress-ours"] in steps  # fmt: skip
    assert ["ip", "-n", "hostbox-egress-ours", "addr", "add", "10.201.0.10/29",
            "dev", "hb200003"] in steps  # fmt: skip
    redirects = [step for step in steps if "mirred" in step]
    assert [(step[step.index("dev") + 1], step[-1]) for step in redirects] == [
        ("tap0", "veth0"), ("veth0", "tap0"),
    ]  # fmt: skip


def test_the_proxy_end_has_the_same_address_at_each_launch_of_one_network():
    """A resumed guest still holds the proxy's link address it learned before the
    suspend, and sends to it until its neighbour entry fails."""
    assert net.proxy_mac(1) == "02:68:62:00:00:01"
    assert net.proxy_mac(4095) == "02:68:62:00:0f:ff"
    assert len({net.proxy_mac(index) for index in net.GUESTS}) == len(net.GUESTS)


def test_the_proxy_namespace_routes_out_through_the_host():
    steps = net.made_proxy("ours", 8191)
    link, proxy = net.out_link("ours"), "hostbox-egress-ours"
    home = f"/proc/{os.getpid()}/ns/net"
    assert steps[:3] == [
        ["ip", "-n", proxy, "link", "add", link, "type", "veth", "peer", "name", "out"],
        ["ip", "-n", proxy, "link", "set", link, "alias", "hostbox:ours"],
        ["ip", "-n", proxy, "link", "set", link, "netns", home],
    ]  # fmt: skip
    assert ["ip", "addr", "add", "10.201.255.249/29", "dev", link] in steps
    assert ["ip", "-n", "hostbox-egress-ours", "route", "add", "default", "via",
            "10.201.255.249"] in steps  # fmt: skip


def test_a_name_is_bound_on_the_host_or_forgotten_when_nothing_holds_it(
    tmp_path, monkeypatch
):
    names, proc = tmp_path / "netns", tmp_path / "proc"
    names.mkdir()
    for name in ("bound", "hidden", "dead"):
        (names / name).touch()
    held = proc / "7" / "root" / "run" / "netns" / "hidden"
    held.parent.mkdir(parents=True)
    held.touch()
    (proc / "self" / "root" / "run" / "netns").mkdir(parents=True)
    (proc / "self" / "root" / "run" / "netns" / "dead").touch()
    namespaces = {names / "bound", held, proc / "self" / "root/run/netns/dead"}
    monkeypatch.setattr(net, "PROC", proc)
    monkeypatch.setattr(net, "is_namespace", lambda path: path in namespaces)
    assert net.recovered(names, "bound") is None
    assert net.recovered(names, "absent") is None
    assert net.recovered(names, "hidden") == [*BIND, str(held), "/run/netns/hidden"]
    assert net.recovered(names, "dead") == [*ON_HOST, "ip", "netns", "delete", "dead"]
    held_by_host = proc / "1" / "root/run/netns/hidden"
    held_by_host.parent.mkdir(parents=True)
    held_by_host.touch()
    namespaces.add(held_by_host)
    assert net.recovered(names, "hidden") == [
        *BIND[3:], str(held_by_host), "/run/netns/hidden"
    ]  # fmt: skip


def test_a_namespace_is_named_on_the_host_and_bound_here_when_unseen(
    tmp_path, wires, monkeypatch
):
    fc._name("hostbox-200005")
    (fc.NETNS / "hostbox-200005").touch()
    held = tmp_path / "proc" / "1" / "root/run/netns/hostbox-200005"
    monkeypatch.setattr(net, "PROC", tmp_path / "proc")
    monkeypatch.setattr(net, "is_namespace", lambda path: path == held)
    fc._name("hostbox-200005")
    assert wires.ran == [
        [*ON_HOST, "ip", "netns", "add", "hostbox-200005"],
        [*ON_HOST, "ip", "netns", "add", "hostbox-200005"],
        [*BIND[3:], str(held), "/run/netns/hostbox-200005"],
    ]


def test_only_a_machine_with_a_network_gets_a_device():
    assert "network-interfaces" not in fc.vm_config(SPEC, "panic=1")
    assert fc.vm_config(PROXIED, "panic=1")["network-interfaces"] == [
        {"iface_id": "eth0", "host_dev_name": "tap0"}
    ]


class Wires:
    """The host's network as the stubbed steps leave it."""

    def __init__(self):
        self.ran, self.members, self.failing = [], set(), set()
        self.proxies, self.asked, self.left, self.rules = [], [], [], []
        self.uids, self.tables, self.started_with = [], {}, []

    def start_proxy(self, install_id, control, given, uid):
        self.proxies.append(Proxy())
        self.uids.append(uid)
        self.started_with.append(self.tables.get(net.proxy_netns(install_id)))
        return self.proxies[-1]

    def ask(self, path, request):
        self.asked.append(request)
        rows = [{"machine": "m-a", "result": "allowed", "count": 2}]
        return {"counts": rows} if "counts" in request else {"ok": True}

    def holds(self, argv):
        return argv[:2] == ["iptables", "-C"] and argv[2:] in self.rules

    def run(self, argv, given=None):
        self.ran.append(argv)
        if " ".join(argv) in self.failing:
            raise base.RuntimeUnavailable(f"{argv[0]}: busy")
        argv = argv[argv.index("--") + 1 :] if argv[0] == "nsenter" else argv
        if argv[:3] == ["ip", "netns", "exec"] and argv[-3:] == ["nft", "-f", "-"]:
            self.tables[argv[3]] = re.findall(r"skuid (\S+)", given)
        if argv[:2] == ["iptables", "-I"]:
            self.rules.insert(0, argv[2:])
        elif argv[:2] == ["iptables", "-D"] and argv[2:] in self.rules:
            self.rules.remove(argv[2:])
        if argv[:3] == ["ip", "netns", "delete"]:
            (fc.NETNS / argv[3]).unlink(missing_ok=True)
        elif argv[-3:-1] == ["link", "delete"]:
            shutil.rmtree(net.HOST_LINKS / argv[-1], ignore_errors=True)
            if argv[-1].startswith("hb"):
                self.members.discard(int(argv[-1][2:]))


class Stubbed(fc.FirecrackerRuntime):
    def _launch(self, vm, spec):
        self._jail(vm).mkdir()
        (fc.NETNS / f"hostbox-{vm.uid}").touch()
        if vm.net is not None:
            (fc.NETNS / net.proxy_netns(self.install_id)).touch()
            host_link(self.install_id, f"hostbox:{self.install_id}")
            self.wires.members.add(vm.uid)
            with self.wiring:
                self._mend()

    async def _wait_ready(self, vm, restored=False):
        return await self._saved(replace(vm, phase="ready"))


def host_link(install_id, alias):
    link = net.HOST_LINKS / net.out_link(install_id)
    link.mkdir(exist_ok=True)
    (link / "ifalias").write_text(f"{alias}\n")
    return link


def stubbed(install_id, tmp_path, wires):
    Stubbed.wires = wires
    made = Stubbed(install_id, tmp_path / "data", jailer="true", firecracker="true")
    made.ran = wires.ran
    for machine in ("m-a", "m-b"):
        made._disk(machine).touch()
    return made


@pytest.fixture
def wires(tmp_path, monkeypatch):
    wires = Wires()
    monkeypatch.setattr(fc, "SLICE", tmp_path / "slice")
    monkeypatch.setattr(fc, "NETNS", tmp_path / "netns")
    monkeypatch.setattr(net, "HOST_LINKS", tmp_path / "links")
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "claims")
    monkeypatch.setattr(net, "run", wires.run)
    monkeypatch.setattr(net, "attempt", wires.run)
    monkeypatch.setattr(net, "members", lambda _: set(wires.members))
    monkeypatch.setattr(net, "start_proxy", wires.start_proxy)
    monkeypatch.setattr(net, "ask", wires.ask)
    monkeypatch.setattr(net, "holds", wires.holds)
    monkeypatch.setattr(
        net, "table_uids", lambda i: wires.tables.get(net.proxy_netns(i), [])
    )
    monkeypatch.setattr(net, "forward_chain", lambda: None)
    monkeypatch.setattr(net, "netns_pids", lambda _: [p.pid for p in wires.left])
    monkeypatch.setattr(fc, "RESTART_SECONDS", 0)
    monkeypatch.setattr(fc, "_run", lambda *argv: wires.run(list(map(str, argv))))
    monkeypatch.setattr(net, "is_namespace", lambda path: True)
    for folder in (fc.SLICE, fc.NETNS, net.HOST_LINKS):
        folder.mkdir()
    return wires


@pytest.fixture
def runtime(tmp_path, wires):
    return stubbed("ours", tmp_path, wires)


def start(runtime, instance, machine, network):
    spec = replace(PROXIED, instance_id=instance, machine_id=machine, network=network)
    return asyncio.run(runtime.ensure_instance(spec))


def test_each_machine_takes_the_first_free_29_and_its_image_keeps_it(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    assert [runtime._read(i).net for i in ("i-a", "i-b")] == [0, 1]
    assert runtime._read("i-b").env["HTTPS_PROXY"] == "http://10.201.0.10:3128"
    (runtime.images / "m-a").mkdir()
    (runtime.images / "m-a" / "net").write_text("2")
    assert runtime._free_net() == 3


def test_an_orphans_29_stays_taken_until_its_network_is_swept(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    old = runtime._read("i-a")
    runtime._record("i-a").unlink()
    listed = [i.instance_id for i in asyncio.run(runtime.list_instances())]
    assert listed == [f"hostbox-{old.uid}"]
    start(runtime, "i-b", "m-b", PROXIED.network)
    assert runtime._read("i-b").net != old.net
    asyncio.run(runtime.destroy_instance(f"hostbox-{old.uid}"))
    assert runtime._free_net() == old.net


def test_destroy_removes_the_machines_end_then_the_last_takes_the_namespace(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    uids = [runtime._read(i).uid for i in ("i-a", "i-b")]
    for instance, uid in zip(("i-a", "i-b"), uids, strict=True):
        runtime.ran.clear()
        asyncio.run(runtime.destroy_instance(instance))
        assert ["ip", "-n", "hostbox-egress-ours", "link", "delete", f"hb{uid}"] in (
            runtime.ran
        )
        assert [*ON_HOST, "ip", "netns", "delete", f"hostbox-{uid}"] in runtime.ran
    assert ["ip", "link", "delete", net.out_link("ours")] in runtime.ran
    assert DROP_PROXY in runtime.ran


def test_a_machine_with_no_network_leaves_the_proxy_namespace_alone(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", base.NoNetwork())
    assert runtime._read("i-b").net is None
    runtime.ran.clear()
    asyncio.run(runtime.destroy_instance("i-b"))
    assert not [step for step in runtime.ran if "hostbox-egress-ours" in step]


def test_of_two_concurrent_destroys_exactly_one_takes_the_namespace(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    both = threading.Barrier(2)
    release = runtime._release

    def released_then_wait(vm):
        release(vm)
        both.wait(timeout=5)

    runtime._release = released_then_wait

    async def destroy_both():
        await asyncio.gather(*map(runtime.destroy_instance, ("i-a", "i-b")))

    runtime.ran.clear()
    asyncio.run(destroy_both())
    assert runtime._vms() == []
    assert runtime.ran.count(DROP_PROXY) == 1
    assert ["ip", "link", "delete", net.out_link("ours")] in runtime.ran
    assert not list(fc.NETNS.iterdir()) and not list(net.HOST_LINKS.iterdir())


def test_a_namespace_that_would_not_go_is_taken_by_the_next_destroy(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    runtime.wires.failing.add(" ".join(DROP_PROXY))
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.destroy_instance("i-a"))
    assert runtime._read("i-a") is not None
    runtime.wires.failing.clear()
    asyncio.run(runtime.destroy_instance("i-a"))
    assert asyncio.run(runtime.list_instances()) == []
    assert not list(fc.NETNS.iterdir())


def test_the_reconciler_removes_a_network_no_record_names(tmp_path, wires):
    store = Store(tmp_path / "db")
    runtime = stubbed(store.meta.install_id, tmp_path, wires)
    reconciler = Reconciler(store, runtime, Converger(store, runtime, ROOMY))
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    uid, proxy = runtime._read("i-a").uid, net.proxy_netns(runtime.install_id)
    runtime._record("i-a").unlink()
    (fc.NETNS / "hostbox-200999").touch()
    (uid_claims.CLAIMS / "200999").symlink_to(tmp_path / "another-install")
    listed = {i.instance_id for i in asyncio.run(runtime.list_instances())}
    assert listed == {f"hostbox-{uid}", "i-b"}
    report = asyncio.run(reconciler.tick())
    assert sorted(report["orphans"]["instances"]) == [f"hostbox-{uid}", "i-b"]
    assert ["ip", "-n", proxy, "link", "delete", f"hb{uid}"] in wires.ran
    assert wires.ran.count([*ON_HOST, "ip", "netns", "delete", proxy]) == 1
    assert [p.name for p in uid_claims.CLAIMS.iterdir()] == ["200999"]
    (fc.NETNS / "hostbox-200999").unlink()
    install = runtime.install_id
    leave_namespace = (fc.NETNS / proxy).touch
    for leave in (leave_namespace, lambda: host_link(install, f"hostbox:{install}")):
        leave()
        assert asyncio.run(reconciler.tick())["orphans"]["instances"] == [proxy]
        assert not list(fc.NETNS.iterdir()) and not list(net.HOST_LINKS.iterdir())
    assert asyncio.run(reconciler.tick())["orphans"]["instances"] == []
    start(runtime, "i-c", "m-a", PROXIED.network)
    assert runtime._read("i-c").uid == uid
    store.close()


def test_a_restart_binds_on_the_host_a_namespace_an_earlier_run_hid(
    tmp_path, wires, monkeypatch
):
    runtime = stubbed("ours", tmp_path, wires)
    start(runtime, "i-a", "m-a", PROXIED.network)
    uid, proxy = runtime._read("i-a").uid, net.proxy_netns("ours")
    held = tmp_path / "proc" / "4242" / "root" / "run" / "netns" / proxy
    held.parent.mkdir(parents=True)
    held.touch()
    (tmp_path / "proc" / "self").mkdir()
    monkeypatch.setattr(net, "PROC", tmp_path / "proc")
    monkeypatch.setattr(net, "is_namespace", lambda path: path == held)
    for descriptor in runtime.locks.values():
        os.close(descriptor)
    wires.ran.clear()
    restarted = stubbed("ours", tmp_path, wires)
    assert wires.ran == [
        [*BIND, str(held), f"/run/netns/{proxy}"],
        [*ON_HOST, "ip", "netns", "delete", f"hostbox-{uid}"],
    ]
    asyncio.run(restarted.destroy_instance("i-a"))
    assert ["ip", "-n", proxy, "link", "delete", f"hb{uid}"] in wires.ran
    assert asyncio.run(restarted.list_instances()) == []


def test_a_restarted_daemon_holds_a_leftovers_disk_until_it_is_swept(tmp_path, wires):
    runtime = stubbed("ours", tmp_path, wires)
    start(runtime, "i-a", "m-a", PROXIED.network)
    uid = runtime._read("i-a").uid
    runtime._record("i-a").unlink()
    for descriptor in runtime.locks.values():
        os.close(descriptor)
    restarted = stubbed("ours", tmp_path, wires)
    with pytest.raises(base.DiskBusy):
        start(restarted, "i-c", "m-a", PROXIED.network)
    with pytest.raises(base.DiskBusy):
        asyncio.run(restarted.remove_disk("m-a"))
    asyncio.run(restarted.destroy_instance(f"hostbox-{uid}"))
    start(restarted, "i-c", "m-a", PROXIED.network)
    asyncio.run(restarted.destroy_instance("i-c"))
    assert restarted.locks == {} and not list(uid_claims.CLAIMS.iterdir())


class CutOff(Exception):
    pass


def test_a_start_cut_off_before_its_record_leaves_a_leftover_to_sweep(
    tmp_path, wires, monkeypatch
):
    runtime = stubbed("ours", tmp_path, wires)
    monkeypatch.setattr(runtime, "_save", lambda vm: (_ for _ in ()).throw(CutOff()))
    with pytest.raises(CutOff):
        start(runtime, "i-a", "m-a", base.NoNetwork())
    for descriptor in runtime.locks.values():
        os.close(descriptor)
    restarted = stubbed("ours", tmp_path, wires)
    [uid] = restarted._held_machines()
    listed = [i.instance_id for i in asyncio.run(restarted.list_instances())]
    assert listed == [f"hostbox-{uid}"]
    asyncio.run(restarted.destroy_instance(f"hostbox-{uid}"))
    start(restarted, "i-a", "m-a", base.NoNetwork())
    assert restarted._read("i-a").phase == "ready"
    asyncio.run(restarted.destroy_instance("i-a"))
    asyncio.run(restarted.remove_disk("m-a"))
    assert not restarted._disk("m-a").exists() and not list(uid_claims.CLAIMS.iterdir())
    assert not list((restarted.jails / "firecracker").iterdir())


def test_a_start_between_its_claim_and_its_record_is_no_leftover(runtime, monkeypatch):
    found, sweeps, save = [], [], runtime._save

    def saved(vm):
        if not sweeps:
            sweep = threading.Thread(target=lambda: found.append(runtime._strays()))
            sweeps.append(sweep)
            sweep.start()
            sweep.join(0.05)
        return save(vm)

    monkeypatch.setattr(runtime, "_save", saved)
    start(runtime, "i-a", "m-a", base.NoNetwork())
    sweeps[0].join()
    assert found == [[]]


def test_a_start_a_restore_and_a_suspend_write_records_off_the_event_loop(
    runtime, monkeypatch
):
    written, write = [], fc.durable.write

    def noted(path, data, mode=0o600):
        written.append((json.loads(data)["phase"], threading.get_ident()))
        write(path, data, mode)

    async def answered(*args):
        return None

    monkeypatch.setattr(fc.durable, "write", noted)
    monkeypatch.setattr(runtime, "_api", answered)
    monkeypatch.setattr(runtime, "_flush", answered)
    monkeypatch.setattr(runtime, "_alive", lambda vm: True)
    monkeypatch.setattr(runtime, "_keep_image", lambda vm: None)
    start(runtime, "i-a", "m-a", base.NoNetwork())
    (fc.SLICE / str(runtime._read("i-a").uid)).mkdir()
    asyncio.run(runtime.suspend_instance("i-a"))
    (runtime.images / "m-b").mkdir(parents=True)
    restore = replace(SPEC, instance_id="i-b", machine_id="m-b", restore=True)
    asyncio.run(runtime.ensure_instance(restore))
    phases = [phase for phase, _ in written]
    restored = ["loading", "paused", "owned", "ready"]
    assert phases == ["booting", "ready", "suspended", *restored]
    assert threading.get_ident() not in {thread for _, thread in written}


COLLIDING = (
    "d96e25d5-ad88-44ab-84d3-f5474b8deb4f",
    "9091b3a6-0cb8-452a-970c-dc0a6291c72c",
)


def test_an_install_never_takes_a_link_its_name_shares_with_another(
    tmp_path, wires, monkeypatch
):
    a = stubbed(COLLIDING[0], tmp_path, wires)
    start(a, "i-a", "m-a", PROXIED.network)
    b = stubbed(COLLIDING[1], tmp_path, wires)
    link = net.HOST_LINKS / net.out_link(a.install_id)
    assert link.name == net.out_link(b.install_id)
    monkeypatch.setattr(net, "ready", lambda _: False)
    monkeypatch.setattr(net, "host_addresses", lambda: [])
    for alias in (f"hostbox:{a.install_id}", ""):
        host_link(a.install_id, alias)
        assert asyncio.run(b.list_instances()) == []
        wires.ran.clear()
        asyncio.run(b.destroy_instance(net.proxy_netns(b.install_id)))
        assert wires.ran == [] and link.is_dir()
        with pytest.raises(base.RuntimeUnavailable, match="another install"):
            b._join(SimpleNamespace(uid=200009, net=3))
        assert wires.ran == [] and link.is_dir()


def test_two_destroys_at_once_both_succeed(runtime):
    start(runtime, "i-a", "m-a", base.NoNetwork())
    both, release = threading.Barrier(2), runtime._release

    def held(vm):
        both.wait(timeout=5)
        release(vm)
        both.wait(timeout=5)

    runtime._release = held

    async def twice():
        ends = (runtime.destroy_instance("i-a"), runtime.destroy_instance("i-a"))
        return await asyncio.gather(*ends, return_exceptions=True)

    assert asyncio.run(twice()) == [None, None]
    assert asyncio.run(runtime.list_instances()) == []


class Proxy:
    """A proxy process as the stubbed launch leaves it."""

    pids = itertools.count(1)

    def __init__(self):
        self.pid, self.ended = next(self.pids), threading.Event()

    def poll(self):
        return -9 if self.ended.is_set() else None

    def kill(self):
        self.ended.set()

    def wait(self):
        self.ended.wait()


def policy(asked):
    return sorted(asked["policy"], key=lambda entry: entry["machine"])


def test_the_proxy_runs_in_the_namespace_as_its_uid_with_no_capabilities():
    argv = net.proxy_argv("ours", "/run/systemd/resolve/resolv.conf", 7, 201003)
    assert argv[:4] == ["ip", "netns", "exec", "hostbox-egress-ours"]
    assert "/run/systemd/resolve/resolv.conf" in argv
    dropped = argv[argv.index("setpriv") + 1 :]
    assert dropped[:6] == [
        "--reuid=201003", "--regid=201003", "--clear-groups", "--inh-caps=-all",
        "--bounding-set=-all", "--no-new-privs",
    ]  # fmt: skip
    assert dropped[6:10] == [net.PYTHON, "-I", "-B", "-c"]
    assert dropped[11:] == ["listen", "7"]


def test_the_proxy_takes_the_egress_package_on_stdin():
    sources = {
        "authority": "A = 1",
        "proxy": "from .authority import A",
        "control": "from .proxy import A\ndef main(argv):\n    print(A, argv)",
    }
    argv = [sys.executable, "-I", "-c", net.LOADER, "listen", "7"]
    said = subprocess.run(argv, input=json.dumps(sources), capture_output=True,
                          text=True, cwd="/", check=True)  # fmt: skip
    assert said.stdout == "1 ['listen', '7']\n"
    assert set(json.loads(net.code())) == {"authority", "proxy", "control"}


def test_the_proxy_resolves_with_the_hosts_upstream_servers(tmp_path, monkeypatch):
    monkeypatch.setattr(net, "RESOLV", tmp_path / "resolv.conf")
    net.RESOLV.write_text("nameserver 10.0.0.2\nsearch example\n")
    assert net.resolver() == str(net.RESOLV)
    net.RESOLV.write_text("nameserver 127.0.0.53\noptions edns0\n")
    assert net.resolver() == str(net.UPSTREAM)


def test_the_route_out_is_masqueraded_on_the_host():
    table = net.nat("ours")
    link = net.out_link("ours")
    assert table.startswith("table ip hostbox-egress-ours {}\n")
    assert f'iifname "{link}" oifname != "{link}" masquerade' in table
    assert "type nat hook postrouting priority srcnat;" in table


IPTABLES = """#!/bin/sh
case "$*" in
    "-n -L DOCKER-USER") exit {docker} ;;
    "-S FORWARD") echo "-P FORWARD {policy}" ;;
esac
"""


@pytest.mark.parametrize(
    ("docker", "policy", "chain"),
    [(0, "DROP", "DOCKER-USER"), (1, "DROP", "FORWARD"), (1, "ACCEPT", None)],
)
def test_the_route_out_is_let_through_only_where_iptables_would_drop_it(
    tmp_path, monkeypatch, docker, policy, chain
):
    fake = tmp_path / "iptables"
    fake.write_text(IPTABLES.format(docker=docker, policy=policy))
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert net.forward_chain() == chain
    monkeypatch.setenv("PATH", str(tmp_path / "none"))
    assert net.forward_chain() is None


def docker_rules(install_id):
    link = net.out_link(install_id)
    return [
        ["DOCKER-USER", "-i", link, "-j", "ACCEPT"],
        ["DOCKER-USER", "-o", link, "-m", "conntrack", "--ctstate",
         "ESTABLISHED,RELATED", "-j", "ACCEPT"],
    ]  # fmt: skip


def test_the_route_out_and_its_replies_alone_pass_dockers_forward_drop(
    runtime, wires, monkeypatch, tmp_path
):
    monkeypatch.setattr(net, "ready", lambda _: False)
    monkeypatch.setattr(net, "host_addresses", lambda: [])
    monkeypatch.setattr(net, "FORWARDING", tmp_path / "ip_forward")
    monkeypatch.setattr(net, "forward_chain", lambda: "DOCKER-USER")
    monkeypatch.setattr(net.shutil, "which", lambda _: "/usr/sbin/iptables")
    runtime._join(SimpleNamespace(uid=200009, net=3))
    assert sorted(wires.rules) == sorted(docker_rules("ours"))
    host_link("ours", "hostbox:ours")
    (fc.NETNS / "hostbox-egress-ours").touch()
    runtime.ran.clear()
    runtime._drop_proxy()
    assert wires.rules == []
    assert {step[1] for step in runtime.ran if step[0] == "iptables"} == {"-D"}
    monkeypatch.setattr(net, "forward_chain", lambda: None)
    runtime._join(SimpleNamespace(uid=200009, net=3))
    assert wires.rules == []


def test_a_join_or_a_restart_puts_back_one_copy_of_a_lost_forward_rule(
    runtime, wires, monkeypatch, tmp_path
):
    monkeypatch.setattr(net, "ready", lambda _: True)
    monkeypatch.setattr(net, "forward_chain", lambda: "DOCKER-USER")
    (fc.NETNS / "hostbox-egress-ours").touch()
    wires.members.add(200009)
    for _ in range(2):
        runtime._join(SimpleNamespace(uid=200009, net=3))
    assert sorted(wires.rules) == sorted(docker_rules("ours"))
    wires.rules.clear()
    restarted = stubbed("ours", tmp_path, wires)
    restarted._mended()
    restarted._mended()
    assert sorted(wires.rules) == sorted(docker_rules("ours"))


def test_a_proxied_start_runs_the_proxy_and_sends_it_the_policy(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    assert len(runtime.wires.proxies) == 1
    assert policy(runtime.wires.asked[-1]) == [
        {"local": "10.201.0.2", "peer": "10.201.0.3", "machine": "m-a",
         "hosts": ["pypi.org"]},
        {"local": "10.201.0.10", "peer": "10.201.0.11", "machine": "m-b",
         "hosts": ["pypi.org"]},
    ]  # fmt: skip
    assert asyncio.run(runtime.egress_counts()) == {("m-a", "allowed"): 2}


def test_update_egress_sends_the_hosts_the_store_holds(runtime, monkeypatch):
    start(runtime, "i-a", "m-a", PROXIED.network)
    with pytest.raises(base.Unsupported):
        asyncio.run(runtime.update_egress("i-a", PROXIED.network))
    runtime.allowed = lambda: {"m-a": ["example.com"]}
    monkeypatch.setattr(runtime, "_alive", lambda vm: True)
    asyncio.run(runtime.update_egress("i-a", base.ProxyOnly(("example.com",))))
    assert policy(runtime.wires.asked[-1])[0]["hosts"] == ["example.com"]
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.update_egress("i-gone", PROXIED.network))


def test_a_proxy_that_exits_is_started_again_with_the_policy(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    sent = runtime.wires.asked[-1]
    runtime.wires.proxies[0].kill()
    deadline = time.monotonic() + 5
    while len(runtime.wires.asked) < 2:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    assert len(runtime.wires.proxies) == 2 and runtime.wires.asked[-1] == sent


def test_the_last_machine_to_leave_stops_the_proxy(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    start(runtime, "i-b", "m-b", PROXIED.network)
    asyncio.run(runtime.destroy_instance("i-a"))
    [proxy] = runtime.wires.proxies
    assert [e["machine"] for e in runtime.wires.asked[-1]["policy"]] == ["m-b"]
    assert proxy.poll() is None
    asyncio.run(runtime.destroy_instance("i-b"))
    assert proxy.poll() is not None and runtime.proxy is None
    assert ["nft", "delete", "table", "ip", "hostbox-egress-ours"] in runtime.ran
    assert asyncio.run(runtime.egress_counts()) == {}


def test_the_proxy_runs_as_a_uid_of_its_installs_own_that_it_gives_back(
    tmp_path, wires
):
    ours = stubbed("ours", tmp_path, wires)
    theirs = stubbed("theirs", tmp_path / "elsewhere", wires)
    start(ours, "i-a", "m-a", PROXIED.network)
    start(theirs, "i-b", "m-b", PROXIED.network)
    mine, other = wires.uids
    guests = {ours._read("i-a").uid, theirs._read("i-b").uid}
    assert len({mine, other, 65534, *guests}) == 5
    assert {mine, other} < set(itertools.islice(ours.uids.microvm_uids(), 8))
    assert stubbed("ours", tmp_path, wires)._proxy_uid() == mine
    asyncio.run(theirs.destroy_instance("i-b"))
    asyncio.run(ours.destroy_instance("i-a"))
    assert not (uid_claims.CLAIMS / str(mine)).is_symlink()
    assert (uid_claims.CLAIMS / str(other)).is_symlink()
    assert [vm.uid for vm in theirs._vms()] == [] and other not in guests


def test_a_proxy_starts_only_once_its_namespace_lets_its_uid_out(tmp_path, wires):
    wires.tables["hostbox-egress-ours"] = ["65534"]
    runtime = stubbed("ours", tmp_path, wires)
    start(runtime, "i-a", "m-a", PROXIED.network)
    uid = str(runtime._proxy_uid())
    loads = [argv for argv in wires.ran if argv[-3:] == ["nft", "-f", "-"]]
    assert loads == [["ip", "netns", "exec", "hostbox-egress-ours", "nft", "-f", "-"]]
    restarted = stubbed("ours", tmp_path, wires)
    restarted._mended()
    assert [argv for argv in wires.ran if argv[-3:] == ["nft", "-f", "-"]] == loads
    assert wires.started_with == [[uid], [uid]]


GRANTED = {"hosts": ["pypi.org"], "header": "authorization", "value": "Bearer real"}


def test_a_secret_reaches_the_proxy_alone_and_leaves_with_its_machine(runtime):
    runtime.grant = lambda name: GRANTED if name == "KEY" else None
    runtime.authority = runtime.root / "egress-authority.json"
    runtime.authority.write_text('{"cert": "C", "key": "K"}')
    chosen = base.ProxyOnly(("pypi.org",), ("KEY", "GONE"))
    start(runtime, "i-a", "m-a", chosen)
    start(runtime, "i-b", "m-b", PROXIED.network)
    env = runtime._read("i-a").env
    assert re.fullmatch(r"hostboxsec_[0-9a-f]{32}", env["KEY"]) and "GONE" not in env
    assert env["SSL_CERT_FILE"] == env["CURL_CA_BUNDLE"] == "/run/hostbox/certs.pem"
    sent = runtime.wires.asked[-1]
    assert sent["authority"] == {"cert": "C", "key": "K"}
    assert policy(sent)[0]["secrets"] == [{"placeholder": env["KEY"]} | GRANTED]
    assert "secrets" not in policy(sent)[1]
    assert "real" not in runtime._record("i-a").read_text()
    asyncio.run(runtime.destroy_instance("i-a"))
    assert "real" not in json.dumps(runtime.wires.asked[-1])
    start(runtime, "i-a", "m-a", chosen)
    assert runtime._read("i-a").env["KEY"] != env["KEY"]
    asyncio.run(runtime.destroy_instance("i-a"))
    asyncio.run(runtime.destroy_instance("i-b"))
    assert runtime.sent is None


def test_a_restore_keeps_the_placeholders_its_memory_image_holds(runtime):
    runtime.grant = lambda name: GRANTED
    start(runtime, "i-a", "m-a", base.ProxyOnly(("pypi.org",), ("KEY", "GONE")))
    old = runtime._read("i-a")
    for name in ("state", "mem"):
        (runtime._jail(old) / name).write_bytes(b"image")
    runtime._keep_image(old)
    assert (runtime.images / "m-a" / "secrets").stat().st_mode & 0o777 == 0o600
    asyncio.run(runtime.destroy_instance("i-a"))
    runtime._api = lambda *_: asyncio.sleep(0)
    chosen = replace(PROXIED, network=base.ProxyOnly(("pypi.org",), ("KEY",)))
    vm, key = asyncio.run(runtime._start(replace(chosen, restore=True))), old.env["KEY"]
    assert vm.secrets == {"KEY": key} == {"KEY": vm.env["KEY"]}
    entries = net.policy([vm], {}, runtime.grant)[0]["secrets"]
    asked = f"GET / HTTP/1.1\r\nHost: pypi.org\r\nAuthorization: {key}\r\n\r\n"
    secrets = [proxy.secret_entry(s) for s in entries]
    head, swapped, *_ = proxy.rewritten(asked.encode(), "pypi.org", 443, secrets)
    assert swapped and b"Bearer real" in head and key.encode() not in head
    asyncio.run(runtime.remove_image("m-a"))
    assert not (runtime.images / "m-a").exists()


def test_the_proxy_keeps_its_files_and_memory_from_its_uid():
    script = net.proxy_argv("ours", "/etc/resolv.conf", 7, 201003)[6]
    assert "mount -t tmpfs -o nosuid,nodev,noexec,mode=0700,uid=201003" in script
    assert script.index("tmpfs /tmp") < script.index("exec \"$@\"")
    assert "prctl(PR_SET_DUMPABLE, 0" in net.LOADER


def test_a_proxy_an_earlier_daemon_left_is_stopped_first(runtime):
    left = subprocess.Popen(["sleep", "30"])
    runtime.wires.left.append(left)
    start(runtime, "i-a", "m-a", PROXIED.network)
    assert left.wait(5) == -9 and len(runtime.wires.proxies) == 1


def test_two_starts_at_once_never_share_a_network(runtime, monkeypatch):
    """The network is chosen where it is claimed: a start that waits for its thread
    cannot have picked the index another start takes meanwhile, which would put two
    machines on one address pair and one machine's hosts in the other's policy."""
    entered, release, claimed = threading.Event(), threading.Event(), runtime._claimed

    def delayed(spec, *rest):
        if spec.machine_id == PROXIED.machine_id:
            entered.set()
            assert release.wait(10)
        return claimed(spec, *rest)

    monkeypatch.setattr(runtime, "_claimed", delayed)
    other = replace(PROXIED, machine_id="m-b", instance_id="i-b")

    async def scenario():
        first = asyncio.create_task(runtime.ensure_instance(PROXIED))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await runtime.ensure_instance(other)
        finally:
            release.set()
        await first
        return [runtime._read(i).net for i in (PROXIED.instance_id, "i-b")]

    one, two = asyncio.run(scenario())
    assert one != two


def test_only_an_add_that_ended_well_records_the_netns_mount_as_hostboxs(
    tmp_path, wires, monkeypatch
):
    proc, record = tmp_path / "proc", tmp_path / "netns-mount"
    (proc / "1").mkdir(parents=True)
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("b1\n")
    run = "26 25 0:23 / /run rw shared:5 - tmpfs tmpfs rw\n"
    bound = "612 26 0:23 /netns /run/netns rw shared:350 - tmpfs tmpfs rw\n"
    (info := proc / "1" / "mountinfo").write_text(run)
    monkeypatch.setattr(net, "PROC", proc)
    synced, seen, write = [], [], net.durable.write
    noted = lambda path, data: synced.append(path) or write(path, data)  # noqa: E731
    monkeypatch.setattr(net.durable, "write", noted)

    def add(*argv):
        seen.append(record.exists())
        info.write_text(run + bound)
        if argv[-1] == "hostbox-200007":
            raise base.RuntimeUnavailable("ip: a partial add")

    monkeypatch.setattr(fc, "_run", add)
    fc._name("hostbox-200005", record)
    assert seen == [False] and record.read_text() == "b1\n" and synced == [record]
    record.unlink()
    fc._name("hostbox-200006", record)
    assert not record.exists()
    info.write_text(run)
    with pytest.raises(base.RuntimeUnavailable):
        fc._name("hostbox-200007", record)
    assert seen == [False, False, False] and not record.exists()  # not known to be ours
