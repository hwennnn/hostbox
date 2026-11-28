import asyncio
import json
import os
import subprocess
import threading
from contextlib import suppress
from pathlib import Path
from time import time
from unittest.mock import Mock, patch

import pytest

from hostbox.cli import template
from hostbox.host.plan import Refused
from hostbox.runtime import agent_client as wire
from hostbox.runtime import base
from hostbox.runtime import firecracker as fc
from hostbox.runtime.firecracker import FirecrackerRuntime, jailer_args, vm_config

NETWORK = base.NoNetwork()
SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, NETWORK, {"A": "b"}, False
)


LIMITER = {
    "bandwidth": {"size": 50 * 2**20, "refill_time": 1000},
    "ops": {"size": 2000, "refill_time": 1000},
}


def test_vm_config_has_every_isolation_setting(monkeypatch):
    monkeypatch.setattr(fc.huge_pages, "THP", Path(__file__))
    assert vm_config(SPEC, "panic=1 8250.nr_uarts=0") == {
        "boot-source": {
            "kernel_image_path": "vmlinux",
            "boot_args": "panic=1 8250.nr_uarts=0",
        },
        "drives": [
            {
                "drive_id": "rootfs",
                "path_on_host": "rootfs",
                "is_root_device": True,
                "is_read_only": True,
                "rate_limiter": LIMITER,
            },
            {
                "drive_id": "data",
                "path_on_host": "data",
                "is_root_device": False,
                "is_read_only": False,
                "cache_type": "Writeback",
                "rate_limiter": LIMITER,
            },
        ],
        "machine-config": {
            "vcpu_count": 2, "mem_size_mib": 256, "huge_pages": "Transparent",
        },
        "vsock": {"guest_cid": 3, "uds_path": "v.sock"},
    }


def test_a_microvm_has_no_metadata_device_and_no_network():
    config = vm_config(SPEC, "panic=1")
    assert "mmds-config" not in config and "network-interfaces" not in config


def test_the_kernel_has_no_serial_console():
    assert "8250.nr_uarts=0" in fc.BOOT_ARGS.read_text().split()


def test_jailer_args_put_the_vm_in_its_own_uid_netns_and_cgroup():
    argv = jailer_args(
        "/bin/jailer", "/bin/firecracker", "/var/lib/jail", 200001, 256, 2, 2**30
    )
    assert argv == [
        "/bin/jailer",
        "--id", "200001",
        "--exec-file", "/bin/firecracker",
        "--uid", "200001",
        "--gid", "200001",
        "--chroot-base-dir", "/var/lib/jail",
        "--cgroup-version", "2",
        "--parent-cgroup", "hostbox.slice",
        "--cgroup", f"memory.max={320 * 2**20}",
        "--cgroup", "pids.max=64",
        "--cgroup", "cpu.max=200000 100000",
        "--cgroup", "cpu.weight=100",
        "--resource-limit", "no-file=1024",
        "--resource-limit", f"fsize={2**30}",
        "--new-pid-ns",
        "--netns", "/var/run/netns/hostbox-200001",
        "--daemonize",
        "--",
        "--api-sock", "fc.sock",
    ]  # fmt: skip


def test_a_reader_slower_than_the_deadline_loses_nothing(monkeypatch):
    monkeypatch.setattr(fc, "FLUSH_SECONDS", 0.05)

    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(3):
            reader.feed_data(wire.frame(wire.STDOUT, b"x" * 2**20))
        reader.feed_data(wire.frame(wire.EXIT, bytes(3)))
        handle = fc._Exec(reader, Mock(), 0)
        output = handle.output()
        first = await anext(output)
        await asyncio.sleep(0.2)
        assert len(first[1]) + sum([len(d) async for _, d in output]) == 3 * 2**20
        status = await handle.wait()
        assert (status.exit_code, status.timed_out) == (0, False)

    asyncio.run(scenario())


def test_a_silent_guest_still_meets_the_deadline(monkeypatch):
    monkeypatch.setattr(fc, "FLUSH_SECONDS", 0.05)

    async def scenario():
        return await fc._Exec(asyncio.StreamReader(), Mock(), 0).wait()

    assert asyncio.run(scenario()).timed_out


def test_a_cancelled_save_holds_the_disk_lock_until_the_copy_ends(tmp_path):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    runtime._disk("m-a").write_bytes(b"AAAA")
    halfway, proceed = threading.Event(), threading.Event()

    def halted_copy(*argv):
        with Path(argv[-2]).open("rb", buffering=0) as source:
            with Path(argv[-1]).open("wb", buffering=0) as target:
                target.write(source.read(2))
                halfway.set()
                assert proceed.wait(5)
                target.write(source.read())

    async def cancel_midway():
        saving = asyncio.create_task(runtime.save_snapshot("m-a", "sn-a"))
        assert await asyncio.to_thread(halfway.wait, 5)
        saving.cancel()
        with suppress(asyncio.CancelledError):
            await saving
        try:
            with pytest.raises(base.DiskBusy):
                runtime._lock("m-a")
        finally:
            proceed.set()
        async with asyncio.timeout(5):
            while "m-a" in runtime.locks:
                await asyncio.sleep(0.001)

    with patch("hostbox.runtime.firecracker._run", halted_copy):
        asyncio.run(cancel_midway())
    assert runtime._snapshot("sn-a").read_bytes() == b"AAAA"
    runtime._lock("m-a")
    runtime._unlock("m-a")


def test_the_boot_args_ship_inside_the_package():
    assert fc.BOOT_ARGS.is_relative_to(Path(fc.__file__).parents[1])


def test_firecracker_is_found_beside_hostbox(tmp_path, monkeypatch):
    (tmp_path / "jailer").touch(mode=0o755)
    monkeypatch.setattr(fc.sys, "executable", str(tmp_path / "python"))
    monkeypatch.setenv("PATH", "")
    assert fc.found("jailer") == str(tmp_path / "jailer")


def test_every_template_version_on_the_host_is_listed_newest_last(tmp_path):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    runtime.templates.mkdir()
    for age, hexdigest in ((200, "b" * 64), (100, "a" * 64)):
        path = runtime.templates / f"base-{hexdigest}.ext4"
        path.touch()
        os.utime(path, (time() - age, time() - age))
    listed = [(x.id, x.version) for x in asyncio.run(runtime.list_templates())]
    assert listed == [("base", "b" * 12), ("base", "a" * 12)]


def test_removing_a_template_removes_exactly_its_root_and_never_base(tmp_path):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    runtime.templates.mkdir()
    digest = "sha256:" + "a" * 64
    for name in ("base", "dev", "other"):
        (runtime.templates / f"{name}-{'a' * 64}.ext4").write_bytes(bytes(2**16))
    taken = (runtime.templates / f"dev-{'a' * 64}.ext4").stat().st_blocks * 512
    assert asyncio.run(runtime.remove_template("dev", digest)) == taken > 0
    left = sorted(p.name for p in runtime.templates.iterdir())
    assert left == [f"base-{'a' * 64}.ext4", f"other-{'a' * 64}.ext4"]
    assert asyncio.run(runtime.remove_template("dev", digest)) == 0
    with pytest.raises(ValueError, match="base"):
        asyncio.run(runtime.remove_template("base", digest))
    assert sorted(p.name for p in runtime.templates.iterdir()) == left
    assert runtime._rootfs("other", digest).name == left[1]
    with pytest.raises(base.RuntimeUnavailable, match="no template"):
        runtime._rootfs("dev", digest)


def test_a_rootfs_says_its_desktop_memory_and_vcpus_in_its_volume_name(tmp_path):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    runtime.templates.mkdir()
    for name, said in (
        ("base", b""), ("desktop", b"hostbox:2048:d:2"), ("old", b"hostbox:2048:d"),
        ("dev", b"hostbox:1024"), ("big", b"hostbox:1024:4"), ("bad", b"hostbox:12:d"),
        ("none", b"hostbox:1024:0"), ("odd", b"hostbox:256:2:2"),
        ("late", b"hostbox:1024:2:d"),
    ):  # fmt: skip
        with (runtime.templates / f"{name}-{'a' * 64}.ext4").open("wb") as file:
            file.write(bytes(1144) + said.ljust(16, b"\0") + bytes(64))
    listed = asyncio.run(runtime.list_templates())
    assert {x.id: (x.desktop, x.min_mem_mib, x.vcpus) for x in listed} == {
        "base": (False, 256, 1), "desktop": (True, 2048, 2), "old": (True, 2048, 1),
        "dev": (False, 1024, 1), "big": (False, 1024, 4),
    }  # fmt: skip
    for x in listed:
        root = runtime.templates / f"{x.id}-{'a' * 64}.ext4"
        assert x.bytes == root.stat().st_blocks * 512


@pytest.mark.parametrize(("labels", "name"), [
    ({}, "hostbox:256"),
    ({"hostbox.desktop": "true", "hostbox.min_mem_mib": "2048", "hostbox.vcpus": "2"},
     "hostbox:2048:d:2"),
    ({"hostbox.min_mem_mib": "1024", "hostbox.vcpus": "1"}, "hostbox:1024"),
    ({"hostbox.desktop": "true", "hostbox.min_mem_mib": "99999", "hostbox.vcpus": "2"},
     None),
    ({"hostbox.vcpus": "0"}, None),
    ({"hostbox.vcpus": "two"}, None),
])  # fmt: skip
def test_export_names_the_volume_for_the_labels_or_refuses(monkeypatch, labels, name):
    said = subprocess.CompletedProcess([], 0, json.dumps(labels), "")
    monkeypatch.setattr(template, "docker", lambda *argv: said)
    if name is None:
        with pytest.raises(Refused):
            template.volume_name("t")
        return
    assert template.volume_name("t") == name
