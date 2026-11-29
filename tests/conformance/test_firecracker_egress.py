import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from test_runtime_contract import appears, contract, guest, sh, spec

from hostbox.api import wire as api
from hostbox.api.routes import egress_hosts
from hostbox.engine.firewall import CHECK_SECONDS, Firewall
from hostbox.runtime import base, uid_claims
from hostbox.runtime import microvm_net as net

pytestmark = pytest.mark.kvm
LISTED, OTHER = "example.com", "example.org"
PROBE = r"""
import json, os, socket, ssl
proxy, port = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")
def through(target):
    with socket.create_connection((proxy, int(port)), timeout=10) as s:
        s.sendall(f"CONNECT {target}:443 HTTP/1.1\r\n\r\n".encode())
        said = s.recv(100).split(b"\r\n")[0].decode()
        if said.endswith("200 Connection established"):
            tls = ssl.create_default_context().wrap_socket(s, server_hostname=target)
            said += " " + tls.version()
        return said
def tried(target):
    try:
        return through(target)
    except OSError as why:
        return type(why).__name__
print(json.dumps({t: tried(t) for t in TARGETS}))
"""
OPENED = "HTTP/1.1 200 Connection established TLS"
OUTSIDERS = """
echo 1 > /proc/sys/net/ipv4/ip_forward
for n in 0 1; do
    ip netns add fwprobe$n
    ip link add fwprobe$n type veth peer name eth0 netns fwprobe$n
    ip addr add 10.203.0.$((n * 4 + 1))/30 dev fwprobe$n
    ip link set fwprobe$n up
    ip -n fwprobe$n addr add 10.203.0.$((n * 4 + 2))/30 dev eth0
    ip -n fwprobe$n link set eth0 up
    ip -n fwprobe$n route add default via 10.203.0.$((n * 4 + 1))
done
"""
KNOCK = "import socket; socket.create_connection(('10.203.0.6', 8000), timeout=3)"
LISTEN = "import signal, socket; s = socket.create_server(('10.203.0.6', 8000))\n"
LISTEN += "signal.pause()"


def knocked(seconds):
    """Whether a namespace that is not hostbox's reaches another through the host."""
    argv = ["ip", "netns", "exec", "fwprobe0", sys.executable, "-c", KNOCK]
    deadline = time.monotonic() + seconds
    while subprocess.run(argv, capture_output=True).returncode:
        if time.monotonic() > deadline:
            return False
    return True


@pytest.fixture
def forward_dropped():
    """The host's FORWARD policy drops, as Docker sets it, and two namespaces that
    are not hostbox's are wired to route through the host: they reach each other
    until the drop is set, and the test checks they no longer do."""
    said = subprocess.run(["iptables", "-S", "FORWARD"], capture_output=True,
                          text=True, check=True).stdout.splitlines()  # fmt: skip
    policy = next(line.split()[2] for line in said if line.startswith("-P "))
    subprocess.run(["sh", "-c", GONE], check=True)
    server = None
    try:
        subprocess.run(["sh", "-ec", OUTSIDERS], check=True)
        argv = ["ip", "netns", "exec", "fwprobe1", sys.executable, "-c", LISTEN]
        server = subprocess.Popen(argv)
        subprocess.run(["iptables", "-P", "FORWARD", "ACCEPT"], check=True)
        assert knocked(10)
        subprocess.run(["iptables", "-P", "FORWARD", "DROP"], check=True)
        yield
    finally:
        subprocess.run(["iptables", "-P", "FORWARD", policy], check=True)
        if server:
            server.kill()
            server.wait()
        subprocess.run(["sh", "-c", GONE], check=True)


GONE = """for n in 0 1; do
    ip netns del fwprobe$n 2>/dev/null
    for _ in $(seq 50); do
        ip link show fwprobe$n >/dev/null 2>&1 || break; sleep 0.1
    done
done"""  # the kernel removes a deleted namespace's veth a moment later


async def through(runtime, *targets):
    line = f"python3 - <<'EOF'\nTARGETS = {list(targets)!r}\n{PROBE}\nEOF"
    status, out, err = await sh(runtime, line)
    assert status.exit_code == 0, err
    return json.loads(out)


def held(pid, namespace):
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    status = dict(line.split(":\t", 1) for line in lines)
    inside = os.stat(f"/proc/{pid}/ns/net").st_ino
    return {
        "uid": status["Uid"].split(), "gid": status["Gid"].split(),
        "groups": status["Groups"].strip(), "caps": int(status["CapEff"], 16),
        "bounding": int(status["CapBnd"], 16), "no_new_privs": status["NoNewPrivs"],
        "in_namespace": inside == os.stat(f"/var/run/netns/{namespace}").st_ino,
    }  # fmt: skip


def forward_rules_in(install_id):
    """hostbox's forward rules as the host's iptables lists them."""
    link = net.out_link(install_id)
    said = subprocess.run(["iptables", "-S"], capture_output=True, text=True)
    return [line for line in said.stdout.splitlines() if link in line]


def lose_forward_rules(install_id):
    chain = net.forward_chain()
    for rule in net.forward_rules(install_id, chain):
        subprocess.run(["iptables", "-D", *rule], check=True)


async def opened_after_restart(runtime, before):
    """A new proxy that has taken its policy is listening."""
    deadline = time.monotonic() + 30
    while not runtime.sent or runtime.sent[0] in (before, None):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.1)
    assert (await through(runtime, OTHER))[OTHER].startswith(OPENED)


@contract
async def test_a_guest_reaches_its_listed_hosts_through_a_proxy_in_its_namespace(
    firecracker_runtimes, forward_dropped
):
    runtime = firecracker_runtimes()
    hosts = {"m-a": [LISTED]}
    runtime.allowed = lambda: dict(hosts)
    await runtime.ensure_disk("m-a", 1, None)
    proxied = replace(spec(runtime), network=base.ProxyOnly((LISTED,)))
    await runtime.ensure_instance(proxied)
    found = await through(runtime, LISTED, OTHER, "localhost", "93.184.215.14")
    assert found.pop(LISTED).startswith(OPENED)
    assert set(found.values()) == {"HTTP/1.1 403 Forbidden"}, found
    counted = await runtime.egress_counts()
    assert counted == {("m-a", "allowed"): 1, ("m-a", "refused"): 3}
    assert not knocked(0)
    namespace = f"hostbox-egress-{runtime.install_id}"
    assert held(runtime.proxy.pid, namespace) == {
        "uid": [str(uid := runtime._proxy_uid())] * 4, "gid": [str(uid)] * 4,
        "groups": "", "caps": 0,
        "bounding": 0, "no_new_privs": "1", "in_namespace": True,
    }  # fmt: skip

    hosts["m-a"] = [OTHER]
    await runtime.update_egress("i-a", base.ProxyOnly((OTHER,)))
    found = await through(runtime, LISTED, OTHER)
    assert found[OTHER].startswith(OPENED)
    assert found[LISTED] == "HTTP/1.1 403 Forbidden"

    before = runtime.proxy.pid
    os.kill(before, signal.SIGKILL)
    await opened_after_restart(runtime, before)

    rules = forward_rules_in(runtime.install_id)
    assert len(rules) == 2
    lose_forward_rules(runtime.install_id)
    hosts["m-b"] = [OTHER]
    await runtime.ensure_disk("m-b", 1, None)
    joined = replace(spec(runtime, "i-b", "m-b"), network=base.ProxyOnly((OTHER,)))
    await runtime.ensure_instance(joined)
    assert (await through(runtime, OTHER))[OTHER].startswith(OPENED)
    assert forward_rules_in(runtime.install_id) == rules

    lose_forward_rules(runtime.install_id)
    with runtime.wiring:
        runtime.proxy = None
        load = ["ip", "netns", "exec", namespace, "nft", "-f", "-"]
        subprocess.run(load, input=net.table(65534), text=True, check=True)
        uid_claims.release(runtime._proxy_uid())
    restarted = firecracker_runtimes()
    restarted.allowed = lambda: dict(hosts)
    await restarted.list_instances()
    assert (await through(restarted, OTHER))[OTHER].startswith(OPENED)
    uid = restarted._proxy_uid()
    assert held(restarted.proxy.pid, namespace)["uid"] == [str(uid)] * 4
    assert net.table_uids(restarted.install_id) == [str(uid)]
    listed = ["ip", "netns", "exec", namespace, "nft", "list", "ruleset"]
    assert "65534" not in subprocess.run(listed, capture_output=True, text=True).stdout
    assert forward_rules_in(runtime.install_id) == rules
    await restarted.destroy_instance("i-b")
    await restarted.destroy_instance("i-a")
    assert restarted.proxy is None and not Path(f"/proc/{before}").exists()
    tables = subprocess.run(["nft", "list", "tables"], capture_output=True, text=True)
    assert namespace not in tables.stdout
    rules = subprocess.run(["iptables", "-S"], capture_output=True, text=True)
    assert net.out_link(runtime.install_id) not in rules.stdout


@contract
async def test_an_allowlist_machine_reaches_its_templates_hosts_with_none_sent(
    firecracker_runtimes, tmp_path
):
    dockerfile = tmp_path / "Dockerfile"
    label = f"LABEL hostbox.egress_hosts='{json.dumps([LISTED])}'"
    dockerfile.write_text(f"FROM hostbox-template-base\n{label}\n")
    template_id, digest = firecracker_runtimes.template(dockerfile)
    runtime = firecracker_runtimes()
    [template] = [t for t in await runtime.list_templates() if t.digest == digest]
    hosts = egress_hosts(template, api.Egress(mode="allowlist"))
    assert hosts == (LISTED,)
    runtime.allowed = lambda: {"m-a": list(hosts)}
    await runtime.ensure_disk("m-a", 1, None)
    chosen = replace(spec(runtime), template_id=template_id, template_digest=digest)
    await runtime.ensure_instance(replace(chosen, network=base.ProxyOnly(hosts)))
    found = await through(runtime, LISTED, OTHER)
    assert found[LISTED].startswith(OPENED)
    assert found[OTHER] == "HTTP/1.1 403 Forbidden"


def flush(install_id):
    """What `nft flush ruleset` takes of this install's, and leaves other work's."""
    nat = ["nft", "delete", "table", "ip", net.proxy_netns(install_id)]
    subprocess.run(nat, check=True)
    lose_forward_rules(install_id)


def routed(install_id, rules):
    held = net.listed_nat(install_id) is not None
    return held and forward_rules_in(install_id) == rules


def host_end(runtime):
    argv = ["ip", "-j", "-4", "addr", "show", "dev", net.out_link(runtime.install_id)]
    said = subprocess.run(argv, capture_output=True, text=True, check=True)
    return json.loads(said.stdout)[0]["addr_info"][0]["local"]


async def table_in_place(argv):
    """The host's table inet hostbox as loaded: another hostboxd may own it here."""
    return 0, "table inet hostbox {}", ""


@contract
async def test_an_allowlist_machine_gets_its_route_back_after_a_flush(
    firecracker_runtimes, forward_dropped
):
    runtime = firecracker_runtimes()
    runtime.allowed = lambda: {"m-a": [LISTED]}
    await runtime.ensure_disk("m-a", 1, None)
    proxied = replace(spec(runtime), network=base.ProxyOnly((LISTED,)))
    await runtime.ensure_instance(proxied)
    assert (await through(runtime, LISTED))[LISTED].startswith(OPENED)
    rules = forward_rules_in(runtime.install_id)
    flush(runtime.install_id)
    found = await through(runtime, LISTED, OTHER)
    assert not found[LISTED].startswith(OPENED), found
    assert found[OTHER] == "HTTP/1.1 403 Forbidden"

    firewall = Firewall(Path("/etc/hostbox/firewall.nft"), run=table_in_place,
                        mend=runtime.mend_route)  # fmt: skip
    checking, end = asyncio.create_task(firewall.run()), host_end(runtime)
    try:
        for again in (False, True):
            if again:
                flush(runtime.install_id)
            flushed = time.monotonic()
            while not routed(runtime.install_id, rules):
                assert time.monotonic() - flushed < CHECK_SECONDS + 3, "no route back"
                await asyncio.sleep(0.05)
            assert firewall.down is None
            found = await through(runtime, LISTED, OTHER, "localhost", end)
            assert found.pop(LISTED).startswith(OPENED), found
            assert set(found.values()) == {"HTTP/1.1 403 Forbidden"}, found
            assert not knocked(0)
        knock = f"import socket; socket.create_connection(('{end}', 22), 3)"
        status, _, _ = await sh(runtime, f'python3 -c "{knock}"')
        assert status.exit_code != 0
    finally:
        checking.cancel()


PEEK = r"""
import os, socket, sys
proc, control = f"/proc/{sys.argv[1]}", sys.argv[2]
for job in (lambda: open(f"{proc}/mem", "rb"), lambda: os.listdir(f"{proc}/fd"),
            lambda: socket.socket(socket.AF_UNIX).connect(control)):  # fmt: skip
    try:
        job()
        print("read")
    except OSError as why:
        print(type(why).__name__)
"""
WAITER = """touch /data/waiting; until [ -e /data/go ]; do sleep 0.1; done
curl -so /dev/null -H "Authorization: $KEY" https://example.com/; touch /data/done"""


def holding(value, *folders):
    """The files under the folders, short of a disk, that hold value."""
    paths = [p for f in folders for p in Path(f).rglob("*") if p.is_file()]
    small = [p for p in paths if not p.is_symlink() and p.stat().st_size < 2**24]
    return [str(p) for p in small if value.encode() in p.read_bytes()]


@contract
async def test_a_secret_reaches_its_proxy_alone_and_goes_with_its_machine(
    firecracker_runtimes, forward_dropped
):
    runtime = firecracker_runtimes()
    real = f"not-a-credential-{uuid4().hex}"
    given = {"hosts": [LISTED], "header": "authorization", "value": f"Bearer {real}"}
    runtime.grant = lambda name: given if name == "KEY" else None
    runtime.authority = runtime.installs / runtime.install_id / "authority.json"
    runtime.allowed = lambda: {"m-a": [LISTED], "m-b": [LISTED]}
    for machine in ("m-a", "m-b"):
        await runtime.ensure_disk(machine, 1, None)
    chosen = replace(spec(runtime), network=base.ProxyOnly((LISTED,), ("KEY",)))
    await runtime.ensure_instance(chosen)
    other = spec(runtime, "i-b", "m-b")
    await runtime.ensure_instance(replace(other, network=base.ProxyOnly((LISTED,))))
    status, out, _ = await sh(runtime, "env; cat /run/hostbox/certs.pem")
    placeholder = runtime._read("i-a").env["KEY"]
    assert status.exit_code == 0 and f"KEY={placeholder}" in out.decode()
    assert runtime.ca["cert"] in out.decode() and real not in out.decode()
    assert real in json.dumps(runtime.sent[1])
    proxy = runtime.proxy.pid
    assert Path(f"/proc/{proxy}/mem").stat().st_uid == 0
    neighbour = firecracker_runtimes("theirs")
    assert neighbour._proxy_uid() not in (runtime._proxy_uid(), 65534)
    for uid in (65534, neighbour._proxy_uid(), runtime._read("i-a").uid):
        argv = ["setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups",
                net.PYTHON, "-I", "-c", PEEK, str(proxy), str(runtime.control)]
        peeked = subprocess.run(argv, capture_output=True, text=True, check=True)
        assert set(peeked.stdout.split()) == {"PermissionError"}, uid
    neighbour._drop_proxy()
    assert holding(real, runtime.root, "/run/hostbox") == []
    assert runtime.authority.stat().st_mode & 0o777 == 0o600
    await runtime.exec("i-a", guest(WAITER))
    await appears(runtime, "/data/waiting")
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await runtime.ensure_instance(replace(chosen, restore=True))
    await sh(runtime, "touch /data/go")
    await appears(runtime, "/data/done")
    assert await runtime.egress_counts() == {("m-a", "substituted"): 1}
    await runtime.destroy_instance("i-a")
    assert real not in json.dumps(runtime.sent) and runtime.proxy.pid == proxy
    claimed = uid_claims.CLAIMS / str(runtime._proxy_uid())
    await runtime.destroy_instance("i-b")
    assert runtime.sent is None and not Path(f"/proc/{proxy}").exists()
    assert not claimed.is_symlink() and not neighbour._proxy_claim()

