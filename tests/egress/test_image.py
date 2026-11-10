import asyncio
import json
import subprocess
import time
from uuid import uuid4

import pytest

from hostbox.egress import docker as egress
from hostbox.runtime.docker_socket import Engine

PROBE = """import socket, sys
for host in sys.argv[2:]:
    with socket.create_connection((sys.argv[1], 3128), timeout=10) as s:
        s.sendall(f"CONNECT {host}:443 HTTP/1.1\\r\\n\\r\\n".encode())
        print(s.recv(200).split(b"\\r\\n")[0].decode())"""
HOSTS = ["localhost", "elsewhere.example", "10.0.0.1", "169.254.169.254"]


def docker(*argv: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    argv = ["docker", *argv]
    return subprocess.run(argv, input=stdin, capture_output=True, text=True)


async def start(name: str, image: str) -> None:
    body = egress.create_body("test-egress", image, user="200003:200003")
    await Engine().request("POST", f"/containers/create?name={name}", body)
    await Engine().request("POST", f"/containers/{name}/start")


@pytest.mark.docker
def test_the_image_runs_locked_down_refuses_and_takes_policy_through_exec():
    name = f"hostbox-egress-test-{uuid4().hex[:12]}"
    image = egress.build(name)
    try:
        asyncio.run(start(name, image))
        info = json.loads(docker("inspect", name).stdout)[0]
        on = info["HostConfig"]
        assert (on["ReadonlyRootfs"], on["CapDrop"], on["PortBindings"]) == (
            True, ["ALL"], {})
        ip = info["NetworkSettings"]["Networks"]["bridge"]["IPAddress"]
        mine = [dict(machine="m_t", local=ip, peer=ip, hosts=HOSTS[::2])]
        for _ in range(50):
            sent = docker("exec", "-i", name, *egress.CONTROL, "policy",
                          stdin=json.dumps(mine))
            if sent.returncode == 0:
                break
            time.sleep(0.1)
        assert json.loads(sent.stdout) == {"ok": True}
        said = docker("exec", name, "python3", "-c", PROBE, ip, *HOSTS)
        assert said.stdout.splitlines() == ["HTTP/1.1 403 Forbidden"] * 4, said.stderr
        counts = docker("exec", name, *egress.CONTROL, "counts").stdout
        row = {"machine": "m_t", "result": "refused", "count": 4}
        assert json.loads(counts) == {"counts": [row]}
        bad = docker("exec", "-i", name, *egress.CONTROL, "policy",
                     stdin=json.dumps([{**mine[0], "machine": "m_u"}, {}]))
        assert bad.returncode != 0 and "error" in json.loads(bad.stdout)
        docker("exec", name, "python3", "-c", PROBE, ip, HOSTS[0])
        counts = docker("exec", name, *egress.CONTROL, "counts").stdout
        assert json.loads(counts) == {"counts": [{**row, "count": 5}]}
        assert docker("exec", name, "touch", "/tmp/x").returncode != 0
        assert info["Config"]["User"] == "200003:200003"
        fds = docker("exec", name, "ls", "/proc/1/fd")
        assert "Permission denied" in fds.stderr, "the proxy stayed dumpable"
        made = json.loads(docker("exec", name, *egress.CONTROL, "authority").stdout)
        assert made["cert"].startswith("-----BEGIN CERTIFICATE-----")
    finally:
        docker("rm", "-f", name)
        docker("rmi", name)
