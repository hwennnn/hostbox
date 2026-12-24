"""A resume on the `Uffd` backend fills the image onto memory the VMM owns, around
the pages its load wrote, its holes unmapped; where that fails, nothing runs."""

import asyncio
import os
import shutil
import socket
import sys
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from test_microvm_net import PROXIED, SPEC
from test_resumed_memory import stood_in
from test_torn_image import resume

from hostbox.runtime import firecracker as fc
from hostbox.runtime import userfault

PAGE = userfault.PAGE
SPANS = [(0x100000000, 0x108000000, 0), (0x200000000, 0x208000000, 0x8000000)]


def filled(runtime, monkeypatch, tmp_path, serve):
    told = []
    stood_in(runtime, monkeypatch, tmp_path, "")
    runtime.filled = True
    monkeypatch.setattr(userfault, "listen", lambda *_: told.append("listen") or
                        type("L", (), {"close": lambda self: None})())  # fmt: skip
    monkeypatch.setattr(userfault, "serve", serve)
    monkeypatch.setattr(fc, "_owned", lambda _, s, i, fresh: told.append((s, fresh)))
    monkeypatch.setattr(runtime, "_frozen", lambda vm, frozen: told.append(frozen))

    async def api(vm, method, path, body):
        told.append((method, body.get("mem_backend") or vm.phase))

    monkeypatch.setattr(runtime, "_api", api)
    return told


def test_a_resume_on_userfaultfd_fills_its_memory_with_its_vmm_frozen_before_it_runs(
    runtime, monkeypatch, tmp_path
):
    """Frozen before the handler lets the range go, the VMM reads no page unwritten."""
    told = filled(runtime, monkeypatch, tmp_path, lambda *a: os.read(a[-1], 1) and (
        told.append("let go") or (4242, SPANS, {7 * PAGE})))  # fmt: skip
    vm = resume(runtime, SPEC.network)
    assert told == ["listen", ("PUT", fc.FILLED["mem_backend"]), True, "let go",
                    (SPANS, {7 * PAGE}), False, ("PATCH", "owned")]  # fmt: skip
    assert vm.phase == "ready" and runtime.filled


FAILS = ["handler mid-load", "handler after the load", "load refused", "load failed",
         "not frozen", "write failed", "cancelled mid-fill"]  # fmt: skip


@pytest.mark.parametrize("case", FAILS)
def test_a_fill_that_fails_runs_nothing_keeps_its_image_and_the_next_resume_maps_it(
    runtime, monkeypatch, tmp_path, caplog, case
):
    """Whatever fails, the VMM is ended before its guest runs, the resume can be tried
    again, and it and every resume after it map their images."""
    ended, writing = threading.Event(), threading.Event()

    def serve(*made):
        case == "handler mid-load" or os.read(made[-1], 1)
        if case.startswith("handler"):
            raise OSError("the VMM sent no userfaultfd")
        return 4242, SPANS, set()

    told = filled(runtime, monkeypatch, tmp_path, serve)
    answer, reclaim, owned = runtime._api, runtime._reclaim, fc._owned

    async def api(vm, method, path, body):
        await answer(vm, method, path, body)
        if path != "/snapshot/load" or not runtime.filled:
            return
        if case == "load refused":
            raise fc._Refused(f"{path}: the backend is not supported")
        if case == "load failed":
            raise fc.base.RuntimeUnavailable(f"{path}: 500")
        while case == "handler mid-load" and not ended.wait(0.01):
            await asyncio.sleep(0)
        if ended.is_set():
            raise fc.base.RuntimeUnavailable("the VMM is gone")

    def frozen(vm, frozen):
        if frozen and case == "not frozen":
            raise OSError("its VMM was not frozen within 5 s")

    def write(*made):
        if runtime.filled and case == "write failed":
            raise OSError("a write moved no byte")
        if runtime.filled and case == "cancelled mid-fill":
            writing.set()
            ended.wait(5)
        owned(*made)

    async def cancelled():
        spec = replace(PROXIED, instance_id="i-restore", network=SPEC.network,
                       restore=True)  # fmt: skip
        resuming = asyncio.ensure_future(runtime.ensure_instance(spec))
        while not writing.is_set():
            await asyncio.sleep(0.001)
        resuming.cancel()
        await resuming

    monkeypatch.setattr(runtime, "_api", api)
    monkeypatch.setattr(runtime, "_frozen", frozen)
    monkeypatch.setattr(fc, "_owned", write)
    monkeypatch.setattr(runtime, "_reclaim", lambda vm: ended.set() or shutil.rmtree(
        tmp_path / "proc") or shutil.rmtree(runtime._group(vm)) or reclaim(vm))
    if case == "cancelled mid-fill":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cancelled())
    else:
        with pytest.raises(fc.base.RuntimeUnavailable):
            resume(runtime, SPEC.network)
    assert ended.is_set() and runtime._read("i-restore") is None
    assert (runtime.images / "m-a").exists()
    assert "m-a: its memory was not filled (" in caplog.text
    assert not runtime.filled and ("PATCH", "owned") not in told
    told.clear()
    assert resume(runtime, SPEC.network).phase == "ready"
    assert ("PUT", fc.LOAD["mem_backend"]) in told


@pytest.mark.skipif(sys.platform != "linux", reason="SO_PEERCRED is Linux's")
def test_a_vmm_that_connects_and_sends_nothing_fails_its_resume_in_time(
    runtime, monkeypatch, tmp_path, caplog
):
    """The handshake's deadline ends the handler, so the resume's cleanup ends too."""
    stood_in(runtime, monkeypatch, tmp_path, "")
    runtime.filled, ended, connected, got = True, threading.Event(), [], []
    serve, reclaim = userfault.serve, runtime._reclaim
    monkeypatch.setattr(userfault, "HANDSHAKE_SECONDS", 1)
    monkeypatch.setattr(userfault, "serve", lambda *made: serve(  # this test's uid
        *made[:3], os.getuid(), made[4]))  # fmt: skip

    async def api(vm, method, path, body):
        if path == "/snapshot/load" and runtime.filled:
            with socket.socket(socket.AF_UNIX) as vmm:
                vmm.connect(str(runtime._jail(vm) / userfault.NAME))
                connected.append(vm.machine_id)
                while not ended.is_set():
                    await asyncio.sleep(0.01)
            raise fc.base.RuntimeUnavailable("the VMM is gone")

    monkeypatch.setattr(runtime, "_api", api)
    monkeypatch.setattr(runtime, "_reclaim", lambda vm: ended.set() or shutil.rmtree(
        tmp_path / "proc") or shutil.rmtree(runtime._group(vm)) or reclaim(vm))

    def try_resume():
        # Both socket peers share this process. Shorten the long xdist path
        # for AF_UNIX and keep the alias alive even if both joins time out.
        fd = os.open(runtime.jails, os.O_DIRECTORY | os.O_RDONLY)
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(runtime, "jails", Path(f"/proc/self/fd/{fd}"))
                with pytest.raises(fc.base.RuntimeUnavailable) as failure:
                    resume(runtime, SPEC.network)
                got.append(failure)
        finally:
            os.close(fd)

    resuming = threading.Thread(target=try_resume, daemon=True)
    try:
        resuming.start()  # fmt: skip
        resuming.join(10)
        assert not resuming.is_alive(), "the resume still waits on the handshake"
    finally:
        ended.set()
        if resuming.is_alive():
            resuming.join(5)
        assert not resuming.is_alive(), "the peer did not stop after cleanup"
    assert connected == ["m-a"] and got, "the resume still waits on the handshake"
    assert "its memory was not filled (the VMM sent no userfaultfd)" in caplog.text
    assert runtime._read("i-restore") is None and (runtime.images / "m-a").exists()
    assert not runtime.filled


@pytest.mark.parametrize("failure", ["image open", "network hold"])
def test_a_fill_whose_setup_fails_reclaims_its_vmm_and_maps_later_images(
    runtime, monkeypatch, tmp_path, failure
):
    # Review: the image's open and the network's hold ran before the fill's way to
    # fail, so a launched VMM was left loading and later resumes stayed on Uffd.
    filled(runtime, monkeypatch, tmp_path, lambda *args: None)
    reclaimed, reclaim = [], runtime._reclaim
    noted = lambda vm: reclaimed.append(vm) or reclaim(vm)  # noqa: E731
    monkeypatch.setattr(runtime, "_reclaim", noted)
    target, opened = runtime.images / "m-a" / "mem", os.open

    def refused(path, *args, **kwargs):
        if path == target:
            raise OSError(5, "the image cannot be read")
        return opened(path, *args, **kwargs)

    def unheld(*_):
        raise OSError(5, "the network was not held")

    if failure == "image open":
        monkeypatch.setattr(os, "open", refused)
    else:
        monkeypatch.setattr(runtime, "_held_off", unheld)
    with pytest.raises(fc.base.RuntimeUnavailable):
        resume(runtime, SPEC.network)
    assert [vm.instance_id for vm in reclaimed] == ["i-restore"]
    assert not runtime.filled and (runtime.images / "m-a").exists()
