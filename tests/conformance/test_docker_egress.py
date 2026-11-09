import asyncio
import json
import subprocess
from dataclasses import replace

import pytest
from test_runtime_contract import sh, spec

from hostbox.runtime import base

LISTED = "example.com"
PROBE = r"""
import errno, json, os, socket, ssl
proxy, port = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")
def through(target):
    with socket.create_connection((proxy, int(port)), timeout=10) as s:
        s.sendall(f"CONNECT {target}:443 HTTP/1.1\r\n\r\n".encode())
        said = s.recv(100).split(b"\r\n")[0].decode()
        if said.endswith("200 Connection established"):
            tls = ssl.create_default_context().wrap_socket(s, server_hostname=target)
            said += " " + tls.version()
        return said
def resolves(name):
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False
def asks_the_engine():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(2)
        query = bytes.fromhex("123401000001000000000000016100") + b"\0\1\0\1"
        try:
            s.sendto(query, ("127.0.0.11", 53))
            return len(s.recv(512))
        except OSError as why:
            return why.errno or "timeout"
def reach(address, port):
    with socket.socket() as s:
        s.settimeout(2)
        return errno.errorcode.get(s.connect_ex((address, port)), "connected")
lines = open("/proc/self/net/dev").read().splitlines()[2:]
print(json.dumps({
    "proxy": proxy, "through": {t: through(t) for t in TARGETS},
    "resolves": {n: resolves(n) for n in NAMES}, "engine_dns": asks_the_engine(),
    "reach": {f"{a}:{p}": reach(a, p) for a, p in REACH},
    "interfaces": sorted(line.split(":")[0].strip() for line in lines),
}))
"""


def proxied(runtime, instance, machine):
    network = base.ProxyOnly((LISTED, "localhost"))
    return replace(spec(runtime, instance, machine), network=network)


async def probe(runtime, instance="i-a", **values):
    given = "".join(f"{key} = {value!r}\n" for key, value in values.items())
    line = f"python3 - <<'EOF'\n{given}{PROBE}\nEOF"
    status, out, err = await sh(runtime, line, instance)
    assert status.exit_code == 0, err
    return json.loads(out)


def docker(*argv):
    subprocess.run(["docker", *argv], check=True, capture_output=True)


def machine_networks(install_id):
    argv = ["docker", "network", "ls", "-q", "--filter", "label=hostbox.machine"]
    argv += ["--filter", f"label=hostbox.install={install_id}"]
    return subprocess.run(argv, capture_output=True, text=True).stdout.split()


def endpoints(container):
    argv = ["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", container]
    found = json.loads(subprocess.run(argv, capture_output=True, text=True).stdout)
    return {name: settings["EndpointID"] for name, settings in found.items()}


async def egress_holds(runtime):
    for instance, machine in (("i-a", "m-a"), ("i-b", "m-b")):
        await runtime.ensure_disk(machine, 1, None)
        await runtime.ensure_instance(proxied(runtime, instance, machine))
    other = (await probe(runtime, "i-b", TARGETS=[], NAMES=[], REACH=[]))["proxy"]
    neighbour = other.rsplit(".", 1)[0] + "." + str(int(other.rsplit(".")[-1]) + 1)
    found = await probe(
        runtime, TARGETS=[LISTED, "example.org", "93.184.215.14", "localhost"],
        NAMES=[LISTED, runtime.proxy, "hostbox-m-b"],
        REACH=[(neighbour, 22), (other, 3128), ("169.254.169.254", 80)],
    )  # fmt: skip
    assert found["through"][LISTED].startswith("HTTP/1.1 200 Connection established T")
    refused = {t: s for t, s in found["through"].items() if t != LISTED}
    assert set(refused.values()) == {"HTTP/1.1 403 Forbidden"}, refused
    assert found["resolves"] == dict.fromkeys(found["resolves"], False)
    assert found["engine_dns"] in ("timeout", 13), found["engine_dns"]
    assert set(found["reach"].values()) == {"ENETUNREACH"}, found["reach"]
    assert [name for name in found["interfaces"] if name[:3] == "eth"] == ["eth0"]
    docker("restart", runtime.proxy)
    await runtime.list_instances()
    again = await probe(runtime, TARGETS=[LISTED], NAMES=[], REACH=[])
    assert again["through"][LISTED].startswith("HTTP/1.1 200")
    docker("network", "disconnect", "-f", "hostbox-m-a", runtime.proxy)
    await runtime.list_instances()
    joined = endpoints(runtime.proxy)
    assert set(joined) == {runtime.proxy, "hostbox-m-a", "hostbox-m-b"}
    again = await probe(runtime, TARGETS=[LISTED], NAMES=[], REACH=[])
    assert again["through"][LISTED].startswith("HTTP/1.1 200")
    await runtime.list_instances()
    assert endpoints(runtime.proxy) == joined
    docker("restart", "hostbox-m-b")
    await runtime.list_instances()
    restarted = await probe(runtime, "i-b", TARGETS=[], NAMES=[], REACH=[])
    assert restarted["engine_dns"] in ("timeout", 13), restarted["engine_dns"]
    docker("rm", "-f", "hostbox-m-a")
    left = {s.instance_id: s.phase for s in await runtime.list_instances()}
    assert left == {"i-a": "exited", "i-b": "ready"}
    for instance in ("i-a", "i-b"):
        await runtime.destroy_instance(instance)
    assert await runtime.list_instances() == []
    assert machine_networks(runtime.install_id) == []


@pytest.mark.docker
def test_a_proxied_guest_reaches_only_its_listed_hosts_and_owns_its_network(
    docker_runtimes,
):
    asyncio.run(asyncio.wait_for(egress_holds(docker_runtimes()), 900))


async def counted(runtime):
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(proxied(runtime, "i-a", "m-a"))
    found = await probe(runtime, TARGETS=["example.org"], NAMES=[], REACH=[])
    assert found["through"] == {"example.org": "HTTP/1.1 403 Forbidden"}
    assert await runtime.egress_counts() == {("m-a", "refused"): 1}
    await runtime.destroy_instance("i-a")
    assert await runtime.egress_counts() == {}


@pytest.mark.docker
def test_the_proxy_counts_a_refused_request_until_its_machine_leaves(docker_runtimes):
    asyncio.run(asyncio.wait_for(counted(docker_runtimes()), 600))
