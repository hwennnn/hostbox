import asyncio
import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_runtime_contract import contract, sh, spec

from hostbox.egress.docker import addresses
from hostbox.runtime import base

pytestmark = pytest.mark.kvm
ENETUNREACH = 101
PROBE = """
import json, socket
found = {}
for address, port in TARGETS:
    with socket.socket() as probe:
        probe.settimeout(2)
        found[f"{address}:{port}"] = probe.connect_ex((address, port))
routes = [line.split()[1] for line in open("/proc/net/route").read().splitlines()[1:]]
devices = sorted(line.split(":")[0].strip()
                 for line in open("/proc/net/dev").read().splitlines()[2:])
print(json.dumps({"found": found, "routes": routes, "devices": devices}))
"""


def host_link(name):
    return subprocess.run(["ip", "link", "show", name], capture_output=True).returncode


PROXIED = base.ProxyOnly(("pypi.org",))


async def probed(runtime, instance, targets):
    """What the guest reaches, and what the proxy counted for the machine its address
    pair names: a probe sends nothing, so the proxy counts it refused."""
    script = f"TARGETS = {targets!r}\n{PROBE}".encode()
    status, out, _ = await sh(runtime, "python3 -", instance, stdin=script)
    assert status.exit_code == 0
    deadline = time.monotonic() + 5
    while not (counted := await runtime.egress_counts()):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.05)
    return json.loads(out), counted


@contract
async def test_a_guest_reaches_the_proxy_namespace_at_2_and_nothing_else(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(replace(spec(runtime), network=PROXIED))
    vm = runtime._read("i-a")
    _, gateway, proxy, _ = addresses(vm.net)
    namespace = f"hostbox-egress-{runtime.install_id}"
    targets = [
        (proxy, 3128), (proxy, 3129), (gateway, 22), ("169.254.169.254", 80),
        ("172.17.0.1", 22), ("10.201.0.11", 3128), ("1.1.1.1", 443),
    ]  # fmt: skip
    seen, counted = await probed(runtime, "i-a", targets)
    assert counted == {("m-a", "refused"): 1}
    reached = {target: code for target, code in seen["found"].items() if code == 0}
    assert reached == {f"{proxy}:3128": 0}
    on_link = [f"{proxy}:3129", f"{gateway}:22"]
    assert 0 not in [seen["found"][target] for target in on_link]
    off = [f"{a}:{p}" for a, p in targets[3:]]
    assert {seen["found"][target] for target in off} == {ENETUNREACH}
    assert "00000000" not in seen["routes"]
    assert [d for d in seen["devices"] if d in ("eth0", "lo")] == ["eth0", "lo"]
    assert env_of(runtime)["HTTPS_PROXY"] == f"http://{proxy}:3128"

    restarted = firecracker_runtimes()
    assert [s.instance_id for s in await restarted.list_instances()] == ["i-a"]
    link = runtime_out_link(namespace)
    await restarted.destroy_instance("i-a")
    deadline = time.monotonic() + 5
    while Path(f"/var/run/netns/hostbox-{vm.uid}").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert not Path(f"/var/run/netns/{namespace}").exists()
    assert host_link(link) != 0


@contract
async def test_a_restored_guest_keeps_its_29(firecracker_runtimes):
    runtime = firecracker_runtimes()
    for machine in ("m-a", "m-b"):
        await runtime.ensure_disk(machine, 1, None)
    proxied = replace(spec(runtime), network=PROXIED)
    await runtime.ensure_instance(proxied)
    index = runtime._read("i-a").net
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    other = replace(proxied, instance_id="i-b", machine_id="m-b")
    await runtime.ensure_instance(other)
    assert runtime._read("i-b").net != index
    await runtime.ensure_instance(replace(proxied, instance_id="i-c", restore=True))
    assert runtime._read("i-c").net == index
    proxy = addresses(index)[2]
    seen, counted = await probed(runtime, "i-c", [(proxy, 3128)])
    assert seen["found"] == {f"{proxy}:3128": 0}
    assert counted.get(("m-a", "refused")) == 1


@contract
async def test_a_network_no_record_names_goes_and_one_of_two_destroys_takes_the_rest(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    proxied = replace(spec(runtime), network=PROXIED)
    for name in ("a", "b", "c"):
        await runtime.ensure_disk(f"m-{name}", 1, None)
        made = replace(proxied, instance_id=f"i-{name}", machine_id=f"m-{name}")
        await runtime.ensure_instance(made)
    uid, namespace = runtime._read("i-a").uid, f"hostbox-egress-{runtime.install_id}"
    link = runtime_out_link(namespace)
    alias = Path(f"/sys/class/net/{link}/ifalias").read_text().strip()
    assert alias == f"hostbox:{runtime.install_id}"
    runtime._record("i-a").unlink()
    listed = {s.instance_id for s in await runtime.list_instances()}
    assert listed == {f"hostbox-{uid}", "i-b", "i-c"}
    await runtime.destroy_instance(f"hostbox-{uid}")
    assert not Path(f"/var/run/netns/hostbox-{uid}").exists()
    proxy = addresses(runtime._read("i-b").net)[2]
    seen, counted = await probed(runtime, "i-b", [(proxy, 3128)])
    assert seen["found"] == {f"{proxy}:3128": 0}
    assert counted.get(("m-b", "refused")) == 1
    again = replace(proxied, instance_id="i-d", machine_id="m-a")
    assert (await runtime.ensure_instance(again)).phase == "ready"
    await asyncio.gather(*map(runtime.destroy_instance, ("i-b", "i-c", "i-d")))
    assert await runtime.list_instances() == []
    assert not Path(f"/var/run/netns/{namespace}").exists()
    assert host_link(link) != 0


def env_of(runtime):
    return runtime._read("i-a").env


def runtime_out_link(namespace):
    said = subprocess.run(
        ["ip", "-n", namespace, "-j", "link", "show", "out"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    peer = json.loads(said.stdout)[0]["link_index"]
    links = json.loads(subprocess.check_output(["ip", "-j", "link", "show"]))
    return next(link["ifname"] for link in links if link["ifindex"] == peer)


@contract
async def test_a_microvm_with_no_network_has_no_device(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(spec(runtime))
    script = f"TARGETS = []\n{PROBE}".encode()
    _, out, _ = await sh(runtime, "python3 -", stdin=script)
    devices = json.loads(out)["devices"]
    assert "eth0" not in devices
    assert runtime._read("i-a").net is None
