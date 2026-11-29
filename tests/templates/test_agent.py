import fcntl
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
import weaken
from cli_rig import Rig

from hostbox.cli.template import build, docker
from hostbox.client.client import Client
from hostbox.egress import authority
from hostbox.egress import docker as egress
from hostbox.runtime.docker_socket import find_docker_socket

ROOT = Path(__file__).parents[2]
NAMED = "ARG HOSTBOX_BASE=hostbox-template-base\nFROM $HOSTBOX_BASE\n"
LISTED, FAKE = "listed.hostbox.test", f"not-a-credential-{uuid4().hex}"
LAUNCH = (
    "import sys, functools, weaken, hostbox.daemon as d, hostbox.runtime.docker as r\n"
    "from hostbox.cli.main import main\n"
    "r.Engine = functools.partial(weaken.Weakened, weaken.stand_ins)\n"
    "d.PORT = 0\nraise SystemExit(main(sys.argv[1:]))\n"
)  # the proxy finds LISTED at the stand-in and trusts the test's authority alone
SERVE = r"""
import socket, ssl, subprocess, sys
subprocess.run(["ip", "address", "add", "11.88.0.2/32", "dev", "lo"], check=True)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(sys.argv[1])
listener = socket.create_server(("11.88.0.2", 443))
print("ready", flush=True)
while True:
    try:
        with context.wrap_socket(listener.accept()[0], server_side=True) as tls:
            head = tls.recv(65536)
            tls.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + head)
    except OSError:
        pass
"""
PROBE = f"""
env | grep -E '^(CLAUDE_CODE_OAUTH_TOKEN|SSL_CERT_FILE|NODE_EXTRA_CA_CERTS)='
claude --version && codex --version
claude --help | grep -c -e --output-format -e --dangerously-skip-permissions
curl -sS -H "Authorization: Bearer $CLAUDE_CODE_OAUTH_TOKEN" https://{LISTED}/
python3 - <<'EOF'
import os, socket, ssl, urllib.parse
proxy = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
for host in ("example.com", "api.anthropic.com"):
    s = socket.create_connection((proxy.hostname, proxy.port), 15)
    s.sendall(f"CONNECT {{host}}:443 HTTP/1.1\\r\\nHost: {{host}}\\r\\n\\r\\n".encode())
    print("CONNECT", host, s.recv(4096).split(b"\\r\\n")[0].decode())
with ssl.create_default_context().wrap_socket(s, server_hostname=host) as tls:
    print("TLS", host, tls.version(), dict(x[0] for x in tls.getpeercert()["issuer"]))
EOF
"""


def images():
    rows = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}")
    mine = ("hostbox-template-base:", "hostbox-template-agent:", "hostbox-egress:")
    return dict(row.split() for row in rows.stdout.splitlines() if row.startswith(mine))


def test_agent_declares_its_default_hosts_and_checks_each_download():
    source = (ROOT / "templates/agent/Dockerfile").read_text()
    assert source.startswith(NAMED)
    label = re.search(r"hostbox\.egress_hosts='(.*?)'", source)[1]
    hosts = ["api.anthropic.com", "pypi.org", "files.pythonhosted.org"]
    assert json.loads(label) == [*hosts, "registry.npmjs.org"]
    assert len(set(re.findall(r"\b[0-9a-f]{128}\b", source))) == 5
    assert source.index("sha512sum -c") < source.index("tar ")


@pytest.fixture
def repo(tmp_path):
    shim, folder = tmp_path / "bin", tmp_path / "repo"
    shim.mkdir()
    (shim / "hostbox").write_text(f'#!/bin/sh\nexec {sys.executable} -m hostbox "$@"\n')
    (shim / "hostbox").chmod(0o755)
    git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(folder)], check=True)
    (folder / "README").write_text("a throwaway repository\n")
    subprocess.run([*git, "add", "README"], check=True)
    subprocess.run([*git, "commit", "-qm", "one"], check=True)

    def worker(rig, *argv):
        return subprocess.run(
            [str(ROOT / "scripts/worker_run.sh"), *argv],
            env=rig.env(PATH=f"{shim}:{rig.env()['PATH']}"), capture_output=True,
            text=True, timeout=600,
        )  # fmt: skip

    def log(*argv):
        return subprocess.run([*git, *argv], capture_output=True, text=True).stdout

    return folder, worker, log


def test_a_failed_worker_run_still_deletes_its_machine(tmp_path, repo):
    folder, worker, log = repo
    (tmp_path / "home").mkdir()
    rig = Rig(tmp_path / "home").up()
    try:
        assert "Usage: scripts/worker_run.sh REPO" in (said := worker(rig)).stderr
        assert said.returncode == 2
        done = worker(rig, str(folder), "a task", "--template", "base",
                      "--agent-cmd", "true")  # fmt: skip
        assert done.returncode == 1, done.stdout + done.stderr
        assert "could not check out the bundle in worker-" in done.stderr
        assert "deleted machine worker-" in done.stderr
        assert "worker-" not in rig("ls").stdout
        assert log("branch", "--list", "worker/*") == ""
    finally:
        rig.stop()


@pytest.mark.docker
def test_a_worker_run_brings_the_stand_ins_commit_back(tmp_path, repo):
    """With the stand-in agent, a secret that is not a credential, and a stand-in TLS
    server for the host it names, in the proxy's network namespace."""
    folder, worker, log = repo
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("r" if lock.exists() else "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        before = images()
        ca, trust, home = authority.authority(), tmp_path / "trust", tmp_path / "home"
        for made in (trust, home):
            made.mkdir()
        (trust / f"{LISTED}.pem").write_text("".join(authority.signed(ca, LISTED)))
        (trust / "ca.pem").write_text(ca["cert"])
        (trust / "serve.py").write_text(SERVE)
        trust.chmod(0o755)
        rig = Rig(home, DOCKER_SOCKET=find_docker_socket(),
                  HOSTBOX_TEST_TRUST=str(trust),
                  PYTHONPATH=str(Path(weaken.__file__).parent))  # fmt: skip
        rig.launch = lambda *argv: [sys.executable, "-c", LAUNCH, *argv]
        install, server = None, None
        try:
            build("base")
            build("agent")
            print(docker("image", "ls", "hostbox-template-agent").stdout)
            client = Client(rig.up("--runtime", "docker").url,
                            (home / ".hostbox/token").read_text())  # fmt: skip
            install = client.host()["installId"]
            secret = {"value": FAKE, "hosts": [LISTED]}
            client.put_secret("CLAUDE_CODE_OAUTH_TOKEN", secret)
            first = client.settle(client.create({
                "name": "proxy", "templateId": "agent",
                "egress": {"mode": "allowlist", "hosts": [LISTED]},
            }), 120)  # fmt: skip
            server = subprocess.Popen(
                ["docker", "run", "--rm", "--label", f"hostbox.install={install}",
                 "--network", f"container:{egress.NAME}-{install}", "--user", "0",
                 "--cap-add", "NET_ADMIN", "-v", f"{trust}:/trust:ro", egress.tag(),
                 "python3", "/trust/serve.py", f"/trust/{LISTED}.pem"],
                stdout=subprocess.PIPE, text=True,
            )  # fmt: skip
            assert server.stdout.readline() == "ready\n"
            client.settle(client.delete(first["id"], "proxy"), 60)
            agent = (ROOT / "tests/templates/stand-in-agent.sh").read_text() + PROBE
            done = worker(rig, str(folder), "write the notes", "--agent-cmd", agent,
                          "--secret", "CLAUDE_CODE_OAUTH_TOKEN", "--allow", LISTED,
                          "--out", str(tmp_path / "out"))  # fmt: skip
            print(done.stdout, done.stderr)
            assert done.returncode == 0
            branch = re.search(r" in branch (worker/\S+):$", done.stdout, re.M)[1]
            made = log("log", "--format=%s", f"main..{branch}")
            assert made == "stand-in: write the notes\n"
            said = Path(re.search(r"^Transcript: (.+)$", done.stdout, re.M)[1])
            assert said.parent == tmp_path / "out"
            said = said.read_bytes().decode()
            assert re.search(r"^CLAUDE_CODE_OAUTH_TOKEN=hostboxsec_[0-9a-f]{32}$",
                             said, re.M)  # fmt: skip
            for seen in ("stand-in committed:", f"Authorization: Bearer {FAKE}\r\n",
                         "SSL_CERT_FILE=/run/hostbox/certs.pem",
                         "CONNECT example.com HTTP/1.1 403",
                         "CONNECT api.anthropic.com HTTP/1.1 200",
                         "TLS api.anthropic.com TLSv1.3"):  # fmt: skip
                assert seen in said, seen
            assert not [m for m in client.machines() if m["name"].startswith("worker")]
        finally:
            rig.stop()
            label = f"label=hostbox.install={install}"
            for found in docker("ps", "-aq", "--filter", label).stdout.split():
                docker("rm", "-f", found)
            for kind in ("volume", "network"):
                for found in docker(kind, "ls", "-q", "--filter", label).stdout.split():
                    docker(kind, "rm", found)
            for link in Path("/run/hostbox/uids").glob("[0-9]*"):
                if link.is_symlink() and str(link.readlink()).startswith(str(install)):
                    link.unlink()
            if server:
                server.wait(30)
            after = images()
            for tag, digest in before.items():
                if after.get(tag) != digest:
                    docker("tag", digest, tag)
            for tag in after.keys() - before.keys():
                docker("rmi", tag)
