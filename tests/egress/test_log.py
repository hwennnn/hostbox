import json
import socket
import subprocess
import sys
import tempfile
import time

from test_proxy import ENTRY, LISTED, LOOP, connect, run

from hostbox.egress import control
from hostbox.egress.proxy import LOG_MOST
from hostbox.runtime import microvm_net as net

SECRETS = ("/simple/private-pkg/", "q-secret", "pass-secret", "header-secret", "user")
PLAIN = ("GET http://user:pass-secret@pypi.example:8080/simple/private-pkg/?q=q-secret"
         " HTTP/1.1\r\nHost: pypi.example\r\nAuthorization: Bearer header-secret"
         "\r\n\r\n")


def log(proxy, machine="m_a"):
    return proxy.log(machine)["connections"]


def test_each_connection_keeps_its_host_port_result_and_bytes_and_nothing_else():
    async def scenario(proxy, ask, port, upstream, sent):
        before = time.time()
        _, body = await ask(connect(LISTED, port))
        await ask(connect("files.example", port))
        await ask(PLAIN)
        rows = log(proxy)
        assert all(before - 1 < row.pop("at") < time.time() + 1 for row in rows)
        assert rows == [
            dict(host=LISTED, port=8080, result="refused", bytesOut=0, bytesIn=0),
            dict(host="files.example", port=port, result="refused", bytesOut=0,
                 bytesIn=0),
            dict(host=LISTED, port=port, result="allowed", bytesOut=len(sent[0]),
                 bytesIn=len(body)),
        ]  # fmt: skip
        kept = json.dumps(proxy.log("m_a"))
        assert not [secret for secret in SECRETS if secret in kept]

    run(scenario)


def test_the_log_is_bounded_newest_first_and_kept_while_its_machine_stays():
    long = ".".join(["a" * 63] * 4)[:253]

    async def scenario(proxy, ask, port, upstream, sent):
        for host in [f"h{n}.example" for n in range(LOG_MOST)] + [long, long + "b"]:
            await ask(connect(host, port))
        hosts, since = [row["host"] for row in log(proxy)], proxy.log("m_a")["since"]
        assert hosts == [long] + [f"h{n}.example" for n in range(LOG_MOST - 1, 0, -1)]
        assert sum(c["count"] for c in proxy.counts()) == LOG_MOST + 2
        proxy.set_policy([{**ENTRY, "hosts": [LISTED, "more.example"]}])
        assert proxy.log("m_a") == {"since": since, "kept": LOG_MOST,
                                    "connections": log(proxy)}  # fmt: skip
        proxy.set_policy([{**ENTRY, "machine": "m_b"}])
        assert proxy.log("m_a") == {"since": None, "kept": LOG_MOST, "connections": []}

    run(scenario)


HARNESS = f"""
async def run(control=None):
    from .proxy import Proxy
    proxy = Proxy()
    proxy.set_policy([dict(machine="m_a", local="{LOOP}", peer="{LOOP}", hosts=[])])
    await (await answering(proxy, control)).serve_forever()
"""


def test_the_firecracker_loader_answers_counts_and_log_on_its_control_socket():
    """The package as the Firecracker proxy loads it, its port 3128 left out."""
    sources = json.loads(net.code())
    sources["control"] += HARNESS
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        path = f"{folder}/c.sock"
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            listener.listen()
            fd = listener.fileno()
            argv = [sys.executable, "-I", "-c", net.LOADER, "listen", str(fd)]
            proxy = subprocess.Popen(argv, stdin=subprocess.PIPE, text=True, cwd="/",
                                     pass_fds=(fd,))  # fmt: skip
        try:
            proxy.stdin.write(json.dumps(sources))
            proxy.stdin.close()
            assert net.ask(path, {"counts": 1}) == {"counts": []}
            said = json.loads(control.send(path, b'{"log": "m_a"}'))["log"]
            assert (said["kept"], said["connections"]) == (LOG_MOST, [])
            assert time.time() - 60 < said["since"] <= time.time()
            assert "error" in json.loads(control.send(path, b'{"log": ["m_a"]}'))
        finally:
            proxy.kill()
            proxy.wait()


def test_a_plain_request_to_an_ipv6_literal_keeps_its_brackets():
    async def scenario(proxy, ask, port, upstream, sent):
        await ask("GET http://[::1]:8080/secret-path HTTP/1.1\r\nHost: [::1]\r\n\r\n")
        rows = log(proxy)
        assert [(r["host"], r["port"], r["result"]) for r in rows] == [
            ("[::1]", 8080, "refused")
        ]
        assert "secret-path" not in json.dumps(proxy.log("m_a"))

    run(scenario)
