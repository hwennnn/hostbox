import asyncio
import json
import os
import signal
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_runtime_contract import contract, sh, spec

from hostbox.runtime import base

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
print(json.dumps({t: through(t) for t in TARGETS}))
"""
OPENED = "HTTP/1.1 200 Connection established TLS"
DOCKER_FORWARD = """
if iptables -nL DOCKER-USER >/dev/null 2>&1; then
    iptables {verb} DOCKER-USER -i hostbox-p+ -j ACCEPT
    iptables {verb} DOCKER-USER -o hostbox-p+ -j ACCEPT
fi
"""


@pytest.fixture
def forwarded():
    """Docker's forward policy would drop the proxy's route out on a host that runs
    both, so the test opens it while it runs."""
    subprocess.run(["sh", "-ec", DOCKER_FORWARD.format(verb="-I")], check=True)
    yield
    subprocess.run(["sh", "-ec", DOCKER_FORWARD.format(verb="-D")], check=True)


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


async def opened_after_restart(runtime, before):
    """A new proxy that has taken its policy is listening."""
    deadline = time.monotonic() + 30
    while not runtime.sent or runtime.sent[0] in (before, None):
        assert time.monotonic() < deadline
        await asyncio.sleep(0.1)
    assert (await through(runtime, OTHER))[OTHER].startswith(OPENED)


@contract
async def test_a_guest_reaches_its_listed_hosts_through_a_proxy_in_its_namespace(
    firecracker_runtimes, forwarded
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
    namespace = f"hostbox-egress-{runtime.install_id}"
    assert held(runtime.proxy.pid, namespace) == {
        "uid": ["65534"] * 4, "gid": ["65534"] * 4, "groups": "", "caps": 0,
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
    await runtime.destroy_instance("i-a")
    assert runtime.proxy is None and not Path(f"/proc/{before}").exists()
    tables = subprocess.run(["nft", "list", "tables"], capture_output=True, text=True)
    assert namespace not in tables.stdout
