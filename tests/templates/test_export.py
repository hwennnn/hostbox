import asyncio
import json
import os
import platform
import re
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import pytest

from hostbox.cli import template
from hostbox.runtime import agent_client as wire
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.firecracker import BOOT_ARGS

ROOT = Path(__file__).parents[2]
KERNEL = ROOT / "templates" / "kernel"
AGENT_PATH = "/usr/local/bin/hostbox-agent"
AGENT_ID = "uid=1000(agent) gid=1000(agent) groups=1000(agent)\n"
GUEST_PROGRAMS = {AGENT_PATH, "/proc/self/exe", "sh", "sort"}


def debugfs(rootfs: Path, request: str, text=True) -> subprocess.CompletedProcess:
    argv = ["docker", "run", "--rm", "--network", "none"]
    argv += ["--label", "hostbox.tools=export", "-v", f"{rootfs.parent}:/in:ro"]
    argv += ["--entrypoint", "debugfs", template.tools()]
    argv += ["-R", request, f"/in/{rootfs.name}"]
    return subprocess.run(argv, check=True, capture_output=True, text=text)


@pytest.mark.docker
def test_a_rebuild_keeps_the_digest_a_stopped_machine_needs(tmp_path):
    name = f"rebuild-{uuid4().hex[:12]}"
    tag = f"hostbox-template-{name}"
    inspect = ["docker", "image", "inspect", "--format", "{{.Id}}"]
    changed = tmp_path / "Dockerfile"
    changed.write_text(f"FROM {tag}:latest\nLABEL hostbox.rebuild={name}\n")
    try:
        first = template.build(name, "base")
        second = template.build(name, dockerfile=changed)
        assert first != second
        found = subprocess.run([*inspect, first], capture_output=True, text=True)
        assert found.stdout.strip() == first
        latest = [*inspect, f"{tag}:latest"]
        found = subprocess.run(latest, capture_output=True, text=True)
        assert found.stdout.strip() == second
    finally:
        listed = ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", tag]
        made = subprocess.run(listed, capture_output=True, text=True).stdout.split()
        subprocess.run(["docker", "rmi", *made], capture_output=True)


@pytest.mark.docker
def test_a_built_base_has_nothing_left_to_upgrade_from_the_pin():
    built = template.build("base")
    asked = "apt-get update -qq && apt-get -s upgrade"
    argv = ["docker", "run", "--rm", "--user", "0", "--entrypoint", "sh", built]
    said = subprocess.run([*argv, "-c", asked], capture_output=True, text=True)
    assert said.returncode == 0, said.stderr
    assert "\n0 upgraded, 0 newly installed" in said.stdout, said.stdout


@pytest.mark.docker
def test_exported_filesystem_has_the_users_and_the_agent(tmp_path):
    template.build("base")
    agent, rootfs = tmp_path / "agent", tmp_path / "base.ext4"
    subprocess.run(["make", "agent", f"AGENT_OUT={agent}"], cwd=ROOT, check=True)

    template.export("base", agent, rootfs)

    passwd = debugfs(rootfs, "cat /etc/passwd").stdout
    assert {"agent:x:1000", "init:x:1001", "desktop:x:1002"} <= {
        ":".join(line.split(":")[:3]) for line in passwd.splitlines()
    }
    inside = debugfs(rootfs, f"cat {AGENT_PATH}", text=False).stdout
    assert inside[:4] == b"\x7fELF" and inside == agent.read_bytes()
    stat = debugfs(rootfs, f"stat {AGENT_PATH}").stdout
    assert re.search(r"User:\s+0\s+Group:\s+0", stat) and "Mode:  0755" in stat
    data = debugfs(rootfs, "stat /data").stdout
    assert re.search(r"User:\s+1000\s+Group:\s+1000", data)
    assert "not found" in debugfs(rootfs, "stat /.dockerenv").stderr
    assert "Filesystem volume name:   hostbox:256\n" in debugfs(rootfs, "stats").stdout
    assert rootfs.stat().st_uid == os.getuid()


def test_workflows_build_the_agent_with_its_entry_point():
    for name in ("check.yml", "release.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text()
        assert "make agent AGENT_OUT=" in workflow
        assert "go build" not in workflow


def test_kernel_config_has_no_module_loading_and_has_vsock():
    config = (KERNEL / "hostbox.config").read_text().splitlines()
    assert "# CONFIG_MODULES is not set" in config
    assert {"CONFIG_VSOCKETS=y", "CONFIG_VIRTIO_VSOCKETS=y"} <= set(config)
    assert "# CONFIG_BPFILTER is not set" in config
    assert "# CONFIG_VSOCKETS_LOOPBACK is not set" in config
    args = BOOT_ARGS.read_text().split()
    assert {"clocksource=kvm-clock", f"init={AGENT_PATH}"} <= set(args)


def test_kernel_config_runs_no_boot_self_tests_and_keeps_the_random_source():
    config = set((KERNEL / "hostbox.config").read_text().splitlines())
    assert {
        "CONFIG_CRYPTO_MANAGER_DISABLE_TESTS=y",
        "# CONFIG_CRYPTO_DRBG_MENU is not set",
        "# CONFIG_CRYPTO_SEQIV is not set",
        "# CONFIG_CRYPTO_DH is not set",
        "# CONFIG_CRYPTO_ECDH is not set",
        "# CONFIG_CRYPTO_JITTERENTROPY is not set",
        "CONFIG_BLK_DEV_LOOP_MIN_COUNT=0",
        "# CONFIG_SECURITY_SELINUX is not set",
    } <= config
    assert not {line for line in config if "RANDOM" in line or "HW_RANDOM" in line}


def test_the_export_image_builds_without_buildkit():
    dockerfile = (ROOT / "templates/export/Dockerfile").read_text()
    assert "--chmod" not in dockerfile and "--chown" not in dockerfile


def first_arg(cmdline: str) -> str:
    return f"tr '\\0' '\\n' < {cmdline} | head -n1"


async def exec_over_vsock(vsock: Path, command: str) -> str:
    reader, writer = await asyncio.open_unix_connection(vsock)
    try:
        writer.write(b"CONNECT 52\n")
        if not (await reader.readline()).startswith(b"OK"):
            raise ConnectionError("the guest is not listening")
        argv = ["sh", "-c", command]
        request = {"argv": argv, "user": "agent", "timeout_seconds": 30}
        writer.write(wire.frame(wire.EXEC, json.dumps(request).encode()))
        output = b""
        while True:
            kind, payload = await wire.read_frame(reader)
            if kind == wire.EXIT:
                return output.decode()
            output += payload
    finally:
        writer.close()


def guest_shell(vsock: Path, command: str) -> str:
    return asyncio.run(asyncio.wait_for(exec_over_vsock(vsock, command), 30))


def first_answer(vsock: Path, vm: subprocess.Popen, seconds: int = 30) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and vm.poll() is None:
        try:
            if answer := guest_shell(vsock, "echo ok"):
                return answer
        except (OSError, RuntimeUnavailable):
            time.sleep(0.05)
    raise TimeoutError("no exec answered")


@pytest.mark.kvm
def test_exported_base_boots_and_answers_an_exec(tmp_path):
    template.build("base")
    rootfs, vsock = tmp_path / "base.ext4", tmp_path / "v.sock"
    template.export("base", Path(os.environ["HOSTBOX_AGENT"]), rootfs)
    args = BOOT_ARGS.read_text().strip()
    config = {
        "boot-source": {
            "kernel_image_path": os.environ["HOSTBOX_KERNEL"],
            "boot_args": f"{args} 8250.nr_uarts=1 console=ttyS0",
        },
        "drives": [
            {
                "drive_id": "rootfs",
                "path_on_host": str(rootfs),
                "is_root_device": True,
                "is_read_only": True,
            }
        ],
        "machine-config": {"vcpu_count": 1, "mem_size_mib": 256},
        "vsock": {"guest_cid": 3, "uds_path": str(vsock)},
    }
    settings, console = tmp_path / "vm.json", tmp_path / "console"
    settings.write_text(json.dumps(config))
    argv = [
        os.environ["HOSTBOX_FIRECRACKER"],
        "--no-api",
        "--config-file",
        str(settings),
    ]
    with console.open("wb") as log:
        vm = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT
        )
    try:
        assert first_answer(vsock, vm) == "ok\n"
        clock = "/sys/devices/system/clocksource/clocksource0"
        expected = {"x86_64": "kvm-clock\n", "aarch64": "arch_sys_counter\n"}
        clocksource = guest_shell(vsock, f"cat {clock}/current_clocksource")
        assert clocksource == expected[platform.machine()]
        assert guest_shell(vsock, first_arg("/proc/1/cmdline")) == f"{AGENT_PATH}\n"
        assert guest_shell(vsock, "test -e /proc/modules; echo $?") == "1\n"
        read_only = guest_shell(vsock, "touch /data/x; echo $?")
        assert "Read-only file system" in read_only and read_only.endswith("1\n")
        assert guest_shell(vsock, "id") == AGENT_ID
        each = first_arg("$p")
        programs = f"for p in /proc/[0-9]*/cmdline; do {each}; done | sort -u"
        assert set(guest_shell(vsock, programs).split()) <= GUEST_PROGRAMS
    except (AssertionError, OSError, RuntimeUnavailable) as failure:
        raise AssertionError(console.read_text()[-4000:]) from failure
    finally:
        vm.kill()
        vm.wait()


def test_the_export_tools_are_not_listed_as_a_template(monkeypatch):
    calls = []

    def docker(*argv, text=True, step=None):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "sha256:tools\n")

    monkeypatch.setattr("hostbox.cli.template.docker", docker)
    assert template.tools() == "sha256:tools"
    words = [word for argv in calls for word in argv]
    assert "hostbox-template-export" not in words
    assert not any(word.startswith("hostbox.template=") for word in words)
