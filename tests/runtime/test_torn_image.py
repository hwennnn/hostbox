"""A memory image a power loss tore: its `net` and `secrets` as a resume reads them,
and `state` and `mem` on disk before the image has its name."""

import asyncio
import json
import logging
import os
from dataclasses import replace

import httpx
import pytest
from test_microvm_net import PROXIED, start

from hostbox.runtime import base, uid_claims
from hostbox.runtime import firecracker as fc

GRANTED = {"value": "real", "header": "Authorization", "format": "Bearer {}"}
KEYED = base.ProxyOnly(("pypi.org",), ("KEY",))
TORN = {"empty": b"", "zero-filled": b"\0" * 16, "not text": b"\xff\xfe"}


def kept(runtime, machine="m-a", net=b"0", secrets=None):
    """The image a suspend left, as each file a cut can leave it."""
    image = runtime.images / machine
    image.mkdir()
    files = dict(run=b"run-1", state=b"s", mem=b"m", net=net, secrets=secrets)
    for name, data in files.items():
        if data is not None:
            (image / name).write_bytes(data)
    return image


def resume(runtime, network=PROXIED.network):
    spec = replace(PROXIED, instance_id="i-restore", network=network, restore=True)
    asyncio.run(runtime.ensure_instance(spec))
    return runtime._read(spec.instance_id)


@pytest.fixture
def answered(runtime, monkeypatch):
    monkeypatch.setattr(runtime, "_api", lambda *_: asyncio.sleep(0))
    runtime.grant = lambda secret: GRANTED
    return runtime


def claims():
    return set(os.listdir(uid_claims.CLAIMS)) if uid_claims.CLAIMS.exists() else set()


def refused_cleanly(runtime, caplog, path, machine="m-a", network=PROXIED.network):
    """The image is refused with one line that names the file and what to run, and
    the start took nothing: no record, no claim, and a boot from the disk works."""
    caplog.set_level(logging.ERROR)
    before = claims()
    with pytest.raises(base.ImageMissing):
        resume(runtime, network)
    said = [r.getMessage() for r in caplog.records if str(path) in r.getMessage()]
    assert len(said) == 1 and f"hostbox start {machine}" in said[0], caplog.text
    assert not [vm for vm in runtime._vms() if vm.machine_id == machine]
    assert claims() == before
    booted = replace(PROXIED, machine_id=machine, instance_id=f"i-{machine}-cold")
    asyncio.run(runtime.ensure_instance(booted))
    assert runtime._read(booted.instance_id).phase == "ready"


OLDER = {
    **{f"net {why}": ("net", data) for why, data in TORN.items()},
    "net missing": ("net", None),
    "net 99999": ("net", b"99999"),
    **{f"secrets {why}": ("secrets", data) for why, data in TORN.items()},
    "secrets cut short": ("secrets", b'{"KEY": "hostboxsec_ab'),
    "secrets a list": ("secrets", b'["KEY"]'),
    "secrets not a placeholder": ("secrets", b'{"KEY": "hostboxsec_short"}'),
}


@pytest.mark.parametrize("name, data", OLDER.values(), ids=OLDER)
def test_a_resume_refuses_an_older_releases_image_it_cannot_read(
    answered, caplog, name, data
):
    """An image with no record is resumed by its `net` and `secrets`, or refused."""
    image = kept(answered, **{name: data})
    refused_cleanly(answered, caplog, image / name, network=KEYED)


def test_a_resume_never_takes_a_net_another_machine_holds(answered, caplog):
    """A guest wakes on the address its memory holds: on another machine's, the
    two would share one end of the proxy, and each the other's hosts."""
    start(answered, "i-b", "m-b", PROXIED.network)
    held = answered._read("i-b").net
    image = kept(answered, net=str(held).encode())
    refused_cleanly(answered, caplog, image / "net")
    assert answered._read("i-b").net == held


def test_an_older_releases_image_with_no_secrets_held_none(answered):
    kept(answered, net=b"3\n")
    vm = resume(answered, network=KEYED)
    assert vm.net == 3 and set(vm.secrets) == {"KEY"}


def test_a_snapshot_firecracker_will_not_load_is_refused_and_the_disk_boots(
    runtime, caplog, monkeypatch
):
    """A torn `state` fails the load. The instance goes, so the disk is free for a
    boot, and the converger gets `ImageMissing`, not a retry that fails again."""

    async def request(vm, method, path, body):
        if path == "/snapshot/load":
            return httpx.Response(400, text='{"fault_message": "crc64 mismatch"}')
        return httpx.Response(204)

    monkeypatch.setattr(runtime, "_request", request)
    image = kept(runtime)
    refused_cleanly(runtime, caplog, image / "state")
    assert "crc64 mismatch" in caplog.text


def test_suspend_syncs_state_and_mem_before_the_image_has_its_name(
    runtime, monkeypatch
):
    """Firecracker syncs the snapshot only while `sync_snapshot_files` is true, its
    default at the pin. Without it a cut could leave a named image of zeros."""
    start(runtime, "i-a", "m-a", PROXIED.network)
    vm = runtime._read("i-a")
    for name in ("state", "mem"):
        (runtime._jail(vm) / name).write_bytes(name.encode() * 1000)
    synced, named, rename = [], [], fc.Path.rename
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.fstat(fd).st_ino))

    def publish(self, to):
        named.append(set(synced))
        return rename(self, to)

    monkeypatch.setattr(fc.Path, "rename", publish)
    runtime._keep_image(vm)
    image = runtime.images / "m-a"
    assert {(image / n).stat().st_ino for n in ("state", "mem")} <= named[-1]


def suspended(runtime, monkeypatch):
    """An image this release's suspend made, of a guest on network 12 holding KEY."""
    runtime.grant = lambda name: GRANTED
    monkeypatch.setattr(runtime, "_free_net", lambda: 12)
    start(runtime, "i-a", "m-a", KEYED)
    old = runtime._read("i-a")
    for name in ("state", "mem"):
        (runtime._jail(old) / name).write_bytes(b"saved guest memory")
    runtime._keep_image(old)
    asyncio.run(runtime.destroy_instance("i-a"))
    return old, runtime.images / "m-a"


TORN_NEW = {
    "record empty": ("meta", lambda data: b""),
    "record zero-filled": ("meta", lambda data: b"\0" * len(data)),
    "record cut short": ("meta", lambda data: data[: len(data) // 2]),
    "record net cut": ("meta", lambda data: data.replace(b'"net": 12', b'"net": 1')),
    "record emptied": ("meta", lambda data: b"{}"),
    "record with no digest": ("meta", lambda data: data.partition(b"\n")[2]),
    "secrets missing": ("secrets", lambda data: None),
    "secrets emptied": ("secrets", lambda data: b"{}"),
    "net cut": ("net", lambda data: data[:1]),
    "net missing": ("net", lambda data: None),
    "run changed": ("run", lambda data: b"run-2"),
}


@pytest.mark.parametrize("name, tear", TORN_NEW.values(), ids=TORN_NEW)
def test_a_resume_refuses_an_image_that_does_not_check_out(
    answered, caplog, monkeypatch, name, tear
):
    """The digest covers the record. The files an older release reads stay beside
    it, for a rollback, and one that says otherwise is torn."""
    _, image = suspended(answered, monkeypatch)
    torn = tear((image / name).read_bytes())
    (image / name).unlink()
    if torn is not None:
        (image / name).write_bytes(torn)
    refused_cleanly(answered, caplog, image / name, network=KEYED)


@pytest.mark.parametrize("record", [True, False], ids=["record", "no record"])
def test_a_resume_keeps_the_network_and_placeholders_a_suspend_kept(
    answered, monkeypatch, record
):
    """Beside the record are `run`, `net`, and `secrets` as an older release writes
    them, which it reads after a rollback, and this one reads with no record."""
    old, image = suspended(answered, monkeypatch)
    assert (image / "run").read_text() == old.run
    assert int((image / "net").read_text()) == old.net == 12
    assert json.loads((image / "secrets").read_text()) == old.secrets
    if not record:
        (image / "meta").unlink()
    vm = resume(answered, network=KEYED)
    assert vm.net == 12 and old.secrets == vm.secrets == {"KEY": vm.env["KEY"]}
