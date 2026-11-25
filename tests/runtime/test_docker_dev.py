import fcntl
import json
import shlex
import subprocess
import tempfile
from itertools import product
from pathlib import Path

import pytest
from cli_rig import Rig
from docker_rig import DockerRun

from hostbox.cli.template import build, docker
from hostbox.client.client import Client, HostboxError
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.store.store import Store

pytestmark = pytest.mark.docker
TASKS = {
    "node": "npm init -y && npm install left-pad@1.3.0 && "
            "node -e \"if(require('left-pad')('x',3)!=='  x')process.exit(1)\"",
    "python": "uv init --bare --python 3.13 && uv add requests==2.32.5 && "
              "uv run python -c 'import requests; print(requests.__version__)'",
    "go": "go mod init example.test/hello && "
          "printf '%s\\n' 'package main' 'func main(){println(\"hello\")}' >main.go "
          "&& go build -o hello . && ./hello",
    "rust": "cargo new --vcs none hello && cd hello && cargo build "
            "&& printf '[toolchain]\\nchannel = \"stable\"\\n' >rust-toolchain.toml "
            "&& cargo build && cargo clippy && cargo fmt --check "
            "&& ./target/debug/hello",
}
INSTALLS = {
    "node": "printf '#!/usr/bin/env node\\nconsole.log(42)\\n' >tool.js && "
            "chmod +x tool.js && npm pkg set bin.dev-tool=tool.js && "
            "npm i -g . && dev-tool",
    "python": "uv tool install cowsay==6.1 && cowsay -t hello",
    "go": "go install . && hello",
    "rust": "cargo install --path hello && hello",
}
HOSTS = ["registry.npmjs.org", "pypi.org", "files.pythonhosted.org"]
VERSIONS = (
    "node --version; npm --version; corepack --version; bun --version; "
    "python3 --version; pip --version; python3 -m venv /data/home/venv; uv --version; "
    "go version; rustup --version; rustc --version; cargo --version; java -version; "
    "javac -version; cc --version; c++ --version; pkg-config --version; git --version; "
    "git lfs version; gh --version; rg --version; fd --version; jq --version; "
    "make --version; unzip -v; zip -v; xz --version; sqlite3 --version; ssh -V; "
    "less --version; ps --version; curl --version; "
    "test -s /etc/ssl/certs/ca-certificates.crt"
)


def tags():
    found = {}
    for name in ("hostbox-template-base", "hostbox-template-dev", "hostbox-egress"):
        rows = docker("image", "ls", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}",
                      "--no-trunc", name).stdout.splitlines()
        found.update(row.split() for row in rows)
    return found


@pytest.fixture(scope="module")
def dev(tmp_path_factory):
    assert not Path("/etc/hostbox").exists(), "use a host without an installed hostbox"
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("r" if lock.exists() else "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        before, cleanup = tags(), DockerRun()
        rig = Rig(tmp_path_factory.mktemp("dev"), DOCKER_SOCKET=find_docker_socket())
        try:
            build("base")
            try:
                digest = build("dev")
            except subprocess.CalledProcessError as error:
                print(error.stderr)
                raise
            rig.up("--runtime", "docker")
            store = Store(rig.home / ".hostbox/hostbox.sqlite3")
            cleanup.install_ids["dev"] = store.meta.install_id
            store.close()
            client = Client(rig.url, (rig.home / ".hostbox/token").read_text())
            listed = client.request("GET", "/v1/templates")["templates"]
            template = next(t for t in listed if t["id"] == "dev")
            assert template["digest"] == digest and template["minMemMiB"] == 1024
            yield client
        finally:
            rig.stop()
            if rig.process:
                print(rig.process.stderr.read()[-6000:])
            cleanup.clean()
            owners = set(cleanup.install_ids.values())
            for owner in owners:
                for command in (("ps", "-aq"), ("volume", "ls", "-q"),
                                ("network", "ls", "-q")):
                    assert not docker(*command, "--filter",
                                      f"label=hostbox.install={owner}").stdout.strip()
            for link in Path("/run/hostbox/uids").glob("[0-9]*"):
                if link.is_symlink() and str(link.readlink()) in owners | {
                    f"{owner}/egress" for owner in owners
                }:
                    link.unlink()
            after = tags()
            for tag, digest in before.items():
                if after.get(tag) != digest:
                    docker("tag", digest, tag)
            for tag in after.keys() - before.keys():
                docker("rmi", tag)
            print("Cleaned test installations and restored template tags:", owners)


def run(client, machine, command, **kwargs):
    request = ({"argv": command} if isinstance(command, list)
               else {"cmd": "set -eu; " + command})
    result = client.exec(machine, request | {"timeoutSeconds": 180} | kwargs)
    assert result["exitCode"] == 0, result
    return result["stdout"] + result["stderr"]


@pytest.mark.parametrize("toolchain", TASKS)
def test_first_task_and_wall(dev, toolchain):
    machine = dev.settle(dev.create({
        "name": toolchain, "templateId": "dev", "vcpus": 2,
        **({"egress": {"mode": "allowlist", "hosts": HOSTS}}
           if toolchain in ("node", "python") else {}),
    }), 120)
    assert machine.get("name") == toolchain and machine["state"] == "running", machine
    mid = machine["id"]
    try:
        assert machine["spec"]["memMiB"] == 1024
        if toolchain in ("go", "rust"):
            assert machine["egress"] == {"mode": "none", "hosts": []}
        print(toolchain, run(dev, mid, TASKS[toolchain]))
        print(run(dev, mid, INSTALLS[toolchain]))
        commands = {
            "node": ["node -e \"require('left-pad')\"", "npm config get prefix"],
            "python": ["uv run python -c 'import requests'"],
            "go": ["go build -o hello .", "go env GOTOOLCHAIN"],
            "rust": ["cargo build", "cargo clippy", "cargo fmt --check"],
        }
        for command in commands[toolchain]:
            cwd = "/data/home/hello" if toolchain == "rust" else "/data/home"
            direct = run(dev, mid, shlex.split(command), cwd=cwd)
            shell = run(dev, mid, command, cwd=cwd)
            if command.endswith(("prefix", "GOTOOLCHAIN")):
                assert direct == shell
        if toolchain == "node":
            print(run(dev, mid, VERSIONS))
            status = run(dev, mid,
                         "id -un; cat /proc/self/status; findmnt -no OPTIONS /")
            assert status.startswith("agent\n") and "ro," in status
            for flag in ("CapEff:\t0000000000000000", "CapBnd:\t0000000000000000",
                         "NoNewPrivs:\t1", "Seccomp:\t2"):
                assert flag in status
            assert not run(dev, mid,
                           "find /usr /opt -xdev -type f -perm /6000 -print").strip()
            for attack in ("touch /usr/local/bin/no", "touch /run/no",
                           "touch /data/desktop/no", "cat /proc/1/environ",
                           "unshare -Ur true", "su root -c id"):
                print(run(dev, mid, f"if {attack}; then exit 1; fi"))
            run(dev, mid, "test ! -S /var/run/docker.sock; "
                "test ! -e /usr/bin/dockerd; touch /data/home/yes /tmp/yes")
            container = docker("ps", "-q", "--filter",
                               f"label=hostbox.machine={mid}").stdout.strip()
            config = json.loads(docker("inspect", "--format",
                                       "{{json .HostConfig}}", container).stdout)
            assert not config["Privileged"] and not config["CapAdd"]
            assert config["CapDrop"] == ["ALL"] and config["ReadonlyRootfs"]
            assert "no-new-privileges" in config["SecurityOpt"]
            uid = int(run(dev, mid, "id -u"))
            for user, mode in product((uid + 1, uid + 2), ("-c", "-lc")):
                check = subprocess.run([
                    "docker", "exec", "--user", f"{user}:{user}", container,
                    "bash", mode,
                    'set -eu; id -un; echo "$PATH"; '
                    'case "$PATH" in */data/home/*) exit 1;; esac; '
                    'test -z "${CARGO_HOME:-}${GOPATH:-}${UV_TOOL_BIN_DIR:-}"; '
                    'npm config get prefix; npm config get userconfig; go env GOPATH; '
                    'uv cache dir',
                ], capture_output=True, text=True)
                assert check.returncode == 0, (check.stdout, check.stderr)
                assert "/data/home" not in check.stdout
            dev.settle(dev.act(mid, "stop", {"timeoutSeconds": 0}), 30)
            dev.settle(dev.act(mid, "start"), 30)
            run(dev, mid, "test -d /data/home/.cache/npm; "
                "node -e \"require('left-pad')\"")
    finally:
        dev.settle(dev.delete(mid, machine["name"]), 30)


def test_dev_refuses_less_than_its_minimum(dev):
    with pytest.raises(HostboxError) as refused:
        dev.create({"name": "too-small", "templateId": "dev", "memMiB": 256})
    assert refused.value.error["code"] == "bad_request"
    assert "needs at least 1024" in refused.value.error["message"]


def test_toolchains_without_image_environment(dev):
    machine = dev.settle(dev.create({"name": "profile", "templateId": "dev"}), 120)
    mid = machine["id"]
    try:
        print(run(dev, mid, "env -i HOME=/data/home PATH=/usr/bin:/bin bash -lc " +
                  shlex.quote('test "$RUSTUP_HOME" = /opt/rustup && '
                              'test "$GOTOOLCHAIN" = local && '
                              'test "$UV_PYTHON_DOWNLOADS" = never')))
        for command in ("cargo --version", "cargo clippy --version",
                        "cargo fmt --version", "go version", "node --version",
                        "python3 --version", "uv --version"):
            for argv in (shlex.split(command), ["bash", "-lc", command]):
                print(run(dev, mid, ["env", "-i", "HOME=/data/home",
                                    "PATH=/usr/local/bin:/usr/bin:/bin", *argv]))
        home = run(dev, mid, ["env", "-i", "HOME=/data/home",
                              "PATH=/usr/local/bin:/usr/bin:/bin",
                              "rustup", "show", "home"])
        assert home.strip() == "/opt/rustup"
    finally:
        dev.settle(dev.delete(mid, "profile"), 30)
