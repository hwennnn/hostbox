"""A secret reaches its listed host through the proxy, and the guest holds only a
placeholder. A TLS server in the proxy's network namespace, at a global address on
its loopback, stands in for each listed host; the proxy trusts the test's own
authority for them. No real credential is used."""

import json
import re
import subprocess
import sys
from time import monotonic
from uuid import uuid4

import pytest
import weaken
from conftest import docker, started

from hostbox.client.client import Client
from hostbox.egress import authority
from hostbox.egress import docker as egress
from hostbox.runtime import microvm_net as net
from hostbox.runtime import uid_claims

LISTED, SECOND = weaken.STAND_INS
REAL = f"not-a-credential-{uuid4().hex}"
SERVE = """
import socket, ssl, subprocess, sys, threading
def answer(listener, context):
    while True:
        conn, _ = listener.accept()
        try:
            with context.wrap_socket(conn, server_side=True) as tls:
                head = b""
                while b"\\r\\n\\r\\n" not in head and (data := tls.recv(4096)):
                    head += data
                tls.sendall(b"HTTP/1.1 200 OK\\r\\nConnection: close\\r\\n"
                            b"Content-Length: %d\\r\\n\\r\\n" % len(head) + head)
        except OSError:
            pass
for name, address in (pair.split("=") for pair in sys.argv[2:]):
    subprocess.run(["ip", "address", "add", f"{address}/32", "dev", "lo"], check=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(f"{sys.argv[1]}/{name}.pem")
    listener = socket.create_server((address, 443))
    threading.Thread(target=answer, args=(listener, context), daemon=True).start()
print("ready", flush=True)
threading.Event().wait()
"""


@pytest.fixture(scope="module")
def stand_in(tmp_path_factory, runtime, template):
    trust = tmp_path_factory.mktemp("trust")
    ca = authority.authority()
    (trust / "ca.pem").write_text(ca["cert"])
    for name in weaken.STAND_INS:
        (trust / f"{name}.pem").write_text("".join(authority.signed(ca, name)))
    (trust / "serve.py").write_text(SERVE)
    hosts = "".join(f"{a} {n}\n" for n, a in weaken.STAND_INS.items())
    (trust / "hosts").write_text(hosts)
    trust.chmod(0o755)
    home = tmp_path_factory.mktemp("secrets")
    rig = started(home, "stand_ins", runtime, template,
                  HOSTBOX_TEST_TRUST=str(trust))  # fmt: skip
    client, server = Client(rig.url, (home / ".hostbox/token").read_text()), None
    try:
        client.put_secret("KEY", {"value": REAL, "hosts": [LISTED]})
        machine = client.settle(client.create({
            "name": "secret-user", "templateId": template[0],
            "egress": {"mode": "allowlist", "hosts": [LISTED, SECOND]},
            "secrets": ["KEY"],
        }))  # fmt: skip
        install = client.host()["installId"]
        served = [f"{name}={address}" for name, address in weaken.STAND_INS.items()]
        inside = ["ip", "netns", "exec", net.proxy_netns(install), sys.executable]
        if runtime == "docker":
            inside = ["docker", "run", "--rm", "--label", f"hostbox.install={install}",
                      "--network", f"container:{egress.NAME}-{install}", "--user", "0",
                      "--cap-add", "NET_ADMIN", "-v", f"{trust}:/trust:ro",
                      egress.tag(), "python3"]  # fmt: skip
        folder = "/trust" if runtime == "docker" else str(trust)
        server = subprocess.Popen([*inside, f"{folder}/serve.py", folder, *served],
                                  stdout=subprocess.PIPE, text=True)  # fmt: skip
        assert server.stdout.readline() == "ready\n"
        yield client, machine["id"], ca["cert"], counted(runtime, install)
    finally:
        rig.clean()
        if server:
            server.wait(30)


def counted(runtime, install):
    if runtime == "docker":
        proxy = f"{egress.NAME}-{install}"
        return lambda: json.loads(docker("exec", proxy, *egress.CONTROL, "counts"))
    control = uid_claims.CLAIMS.parent / f"egress-{install}.sock"
    return lambda: net.ask(control, {"counts": 1})


def run(client, machine, script, stdin=""):
    body = {"argv": ["bash", "-c", script], "stdin": stdin, "timeoutSeconds": 60}
    return client.exec(machine, body)


def test_a_secret_reaches_its_host_and_nothing_else(stand_in):
    client, machine, ca, counts = stand_in
    env = run(client, machine, "env")["stdout"]
    placeholder = re.search(r"^KEY=(hostboxsec_[0-9a-f]{32})$", env, re.M)[1]
    assert REAL not in env
    sent = '-H "Authorization: Bearer $KEY"'
    listed = run(client, machine, f"curl -sS {sent} https://{LISTED}/")
    assert f"Authorization: Bearer {REAL}\r\n" in listed["stdout"], listed
    assert placeholder not in listed["stdout"]
    trusting = f"cat > /tmp/theirs.pem && curl -sS --cacert /tmp/theirs.pem {sent}"
    second = run(client, machine, f"{trusting} https://{SECOND}/", ca)
    assert f"Authorization: Bearer {placeholder}\r\n" in second["stdout"], second
    unlisted = run(client, machine, "curl -sS https://unlisted.hostbox.test/")
    assert unlisted["exitCode"] != 0 and "403" in unlisted["stderr"], unlisted
    said = counts()["counts"]
    mine = {row["result"]: row["count"] for row in said if row["machine"] == machine}
    assert mine == {"substituted": 1, "allowed": 1, "refused": 1}


def test_a_running_machines_hosts_change_with_no_restart(stand_in):
    client, machine, ca, _ = stand_in
    before = client.machine(machine)
    reach = f"cat > /tmp/theirs.pem && curl -sS --cacert /tmp/theirs.pem https://{SECOND}/"

    def allow(*hosts):
        egress = {"mode": "allowlist", "hosts": list(hosts)}
        answer = client.update(machine, {"egress": egress})
        operation = client.request("GET", f"/v1/operations/{answer['operationId']}")
        assert client.wait(operation, 2)["state"] == "succeeded"

    allow(LISTED)
    refused = run(client, machine, reach, ca)
    assert refused["exitCode"] != 0 and "403" in refused["stderr"], refused
    began = monotonic()
    allow(LISTED, SECOND)
    answered = run(client, machine, reach, ca)
    assert answered["exitCode"] == 0 and monotonic() - began < 2, answered
    after = client.machine(machine)
    assert after["runtime"]["instanceId"] == before["runtime"]["instanceId"]
    assert after["runStartedAt"] == before["runStartedAt"]
