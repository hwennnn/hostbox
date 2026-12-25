import asyncio
import json
import os
import stat

import pytest

from hostbox import durable
from hostbox.runtime import base, uid_claims
from hostbox.runtime import firecracker as fc
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime

BAD = {
    "zero bytes": lambda good: b"",
    "truncated": lambda good: good[: len(good) // 2],
    "wrong shape": lambda good: b'["i-a"]',
    "missing a field": lambda good: json.dumps({"instance_id": "i-a"}).encode(),
}


def _spec(machine: str) -> base.InstanceSpec:
    return base.InstanceSpec(
        f"i-{machine}", machine, "ours", "run-1", "sha256:b", 2, 256,
        base.NoNetwork(), {}, False,
    )  # fmt: skip


def _runtime(root) -> FirecrackerRuntime:
    runtime = FirecrackerRuntime("ours", root, "/usr/bin/true", "/usr/bin/true")

    async def api(*_):
        pass

    runtime._api = api
    return runtime


def _restarted(runtime, root) -> FirecrackerRuntime:
    for descriptor in runtime.locks.values():
        os.close(descriptor)
    return _runtime(root)


@pytest.fixture
def disks(tmp_path, monkeypatch):
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "uids")
    monkeypatch.setattr(fc, "NETNS", tmp_path / "netns")
    monkeypatch.setattr(fc, "_run", lambda *argv: None)
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    runtime = _runtime(tmp_path)
    (tmp_path / "templates" / "base-b.ext4").parent.mkdir(exist_ok=True)
    (tmp_path / "templates" / "base-b.ext4").write_bytes(b"root")
    (tmp_path / "templates" / "vmlinux-1").write_bytes(b"kernel")
    for machine in ("m-a", "m-b", "m-c"):
        runtime._disk(machine).write_bytes(f"file on {machine}".encode())
    return runtime


@pytest.fixture
def host(disks):
    """Three machines with disks, two of them with an instance."""
    for machine in ("m-a", "m-b"):
        asyncio.run(disks.ensure_instance(_spec(machine)))
    return disks


@pytest.mark.parametrize("reboot", [False, True], ids=["restart", "reboot"])
@pytest.mark.parametrize("bad", BAD.values(), ids=BAD.keys())
def test_an_unreadable_record_ends_its_instance_and_keeps_its_disk(
    host, tmp_path, caplog, bad, reboot
):
    record, uid = host._record("i-m-a"), host._read("i-m-a").uid
    other = host._record("i-m-b").read_bytes()
    record.write_bytes(bad(record.read_bytes()))
    if reboot:
        for claim in uid_claims.CLAIMS.iterdir():
            claim.unlink()
    again = _restarted(host, tmp_path)
    assert str(record) in caplog.text and not record.exists()
    listed = {i.instance_id: i for i in asyncio.run(again.list_instances())}
    assert set(listed) == {"i-m-b", f"hostbox-{uid}"}
    assert listed[f"hostbox-{uid}"].phase == "exited"
    with pytest.raises(base.DiskBusy):
        asyncio.run(again.ensure_instance(_spec("m-a")))
    asyncio.run(again.destroy_instance(f"hostbox-{uid}"))
    assert not (uid_claims.CLAIMS / str(uid)).exists()
    assert not (again.jails / "firecracker" / str(uid)).exists()
    assert [i.instance_id for i in asyncio.run(again.list_instances())] == ["i-m-b"]
    assert again._disk("m-a").read_bytes() == b"file on m-a"
    asyncio.run(again.ensure_instance(_spec("m-a")))
    asyncio.run(again.destroy_instance("i-m-a"))
    asyncio.run(again.remove_disk("m-a"))
    assert host._record("i-m-b").read_bytes() == other
    assert again._disk("m-b").read_bytes() == b"file on m-b"
    assert again._disk("m-c").read_bytes() == b"file on m-c"


def test_a_record_is_written_through_the_durable_helper(disks, tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    info = proc / "1/mountinfo"
    boot = proc / "sys/kernel/random/boot_id"
    info.parent.mkdir(parents=True)
    boot.parent.mkdir(parents=True)
    boot.write_text("boot-a\n")
    run = "26 25 0:23 / /run rw - tmpfs tmpfs rw\n"
    info.write_text(run)
    monkeypatch.setattr(fc.net, "PROC", proc)
    written, write = [], durable.write

    def record(path, data):
        written.append(path)
        write(path, data)

    monkeypatch.setattr(durable, "write", record)
    asyncio.run(disks.ensure_instance(_spec("m-a")))
    marker = tmp_path / "netns-mount"
    assert written == [disks._record("i-m-a"), marker]
    assert marker.read_text() == "boot-a\n"

    # Model the bind left by the first successful ip netns add.
    info.write_text(run + "612 26 0:23 /netns /run/netns rw - tmpfs tmpfs rw\n")
    written.clear()
    asyncio.run(disks.ensure_instance(_spec("m-c")))
    assert written == [disks._record("i-m-c")]


def test_the_helper_syncs_the_file_then_renames_then_syncs_the_folder(
    tmp_path, synced
):
    durable.write(tmp_path / "record.json", b"{}")
    assert synced == ["fsync file", "rename", "fsync folder"]
    assert (tmp_path / "record.json").read_bytes() == b"{}"
    assert stat.S_IMODE((tmp_path / "record.json").stat().st_mode) == 0o600
    assert [p.name for p in tmp_path.iterdir()] == ["record.json"]


MADE = {"cert": "c", "key": "k"}


async def _said(*_):
    return json.dumps(MADE).encode()


@pytest.mark.parametrize("kind", ["firecracker", "docker"])
@pytest.mark.parametrize("bad", [b"", b'{"cert": "x"', b"[]"], ids=str)
def test_an_unreadable_authority_is_made_again(
    tmp_path, monkeypatch, caplog, bad, kind
):
    monkeypatch.setattr(fc.authority, "authority", lambda: MADE)
    path = tmp_path / "egress-authority.json"
    path.write_bytes(bad)
    if kind == "docker":
        runtime = DockerRuntime("ours", engine=object(), authority=path)
        runtime._said = _said
        asyncio.run(runtime._authority())
    else:
        runtime = FirecrackerRuntime(
            "ours", tmp_path, "/usr/bin/true", "/usr/bin/true", authority=path
        )
        runtime._authority()
    assert runtime.ca == MADE and json.loads(path.read_text()) == MADE
    assert str(path) in caplog.text


def _change(record, fields):
    record.write_bytes(json.dumps(json.loads(record.read_bytes()) | fields).encode())


def test_a_field_from_a_newer_release_does_not_end_the_guest(host, tmp_path, caplog):
    record = host._record("i-m-a")
    _change(record, {"new": 1})
    (host.records / ".i-m-a.json.cut.tmp").write_bytes(b"")
    again = _restarted(host, tmp_path)
    listed = sorted(i.instance_id for i in asyncio.run(again.list_instances()))
    assert listed == ["i-m-a", "i-m-b"] and record.exists() and not caplog.text
    assert [p.name for p in host.records.iterdir() if p.name.startswith(".")] == []


@pytest.mark.parametrize("field", ["started_at", "env", "mem_mib", "phase", "run"])
def test_a_field_of_the_wrong_kind_is_an_unreadable_record(host, tmp_path, field):
    record = host._record("i-m-a")
    _change(record, {field: None})
    again = _restarted(host, tmp_path)
    listed = {i.instance_id for i in asyncio.run(again.list_instances())}
    assert "i-m-b" in listed and "i-m-a" not in listed and not record.exists()


def test_two_writers_never_share_a_temporary_file(tmp_path, monkeypatch):
    named, rename = [], os.rename
    monkeypatch.setattr(os, "rename", lambda a, b: (named.append(a), rename(a, b)))
    for data in (b"one", b"two"):
        durable.write(tmp_path / "record.json", data)
    assert len(set(named)) == 2 and (tmp_path / "record.json").read_bytes() == b"two"
