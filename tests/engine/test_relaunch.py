import errno
import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from rig import Rig, bounded

from hostbox.domain.lifecycle import SAYS
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import ATTEMPT_SECONDS
from hostbox.runtime import firecracker as fc
from hostbox.runtime import uid_claims
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.fake import Crashed


@bounded
async def test_a_create_whose_guest_died_with_the_host_launches_again(tmp_path):
    rig = Rig(tmp_path / "db")
    rig.runtime.faults.crash_after.add("ensure_instance")
    rig.ask(T.CREATE)
    try:
        await rig.converger.settle()
    except Crashed:
        pass
    (died,) = await rig.runtime.list_instances()
    rig.runtime.die(died.instance_id)
    rig.restart()
    await rig.converger.settle()
    assert (rig.machine().state, rig.operation().state) == (
        S.RUNNING,
        OpState.SUCCEEDED,
    )
    assert [i.phase for i in await rig.runtime.list_instances()] == ["ready"]


@bounded
async def test_a_guest_that_never_boots_still_gives_up(tmp_path):
    rig = Rig(tmp_path / "db")
    launch = rig.runtime.ensure_instance

    async def dies(spec):
        await launch(spec)
        rig.runtime.die(spec.instance_id)
        return (await rig.runtime.list_instances())[0]

    rig.runtime.ensure_instance = dies
    await rig.play(T.CREATE)
    assert (rig.machine().state, rig.operation().error_code) == (
        S.STOPPED,
        "start_failed",
    )
    assert sum(rig.clock.naps) >= ATTEMPT_SECONDS
    assert rig.operation().error_message == "guest exited: exited"
    assert await rig.runtime.list_instances() == []


def firecracker(root, monkeypatch, boots):
    """No guest really runs here: a boot leaves a booting record with no process,
    as a host that lost power does, until the boot `boots` says comes good."""
    monkeypatch.setattr(uid_claims, "CLAIMS", root / "uids")
    monkeypatch.setattr(fc, "_run", lambda *argv: None)
    monkeypatch.setattr(os, "fchown", lambda *_: None)

    def made(install_id):
        runtime = fc.FirecrackerRuntime(
            install_id, root, "/usr/bin/true", "/usr/bin/true"
        )
        (root / "templates").mkdir(exist_ok=True)
        (root / "templates" / "base-b.ext4").write_bytes(b"root")
        (root / "templates" / "vmlinux-1").write_bytes(b"kernel")
        runtime._disk("m_1").write_bytes(b"a file")
        runtime._alive = lambda vm: vm.phase == "ready"
        launch = runtime._launch

        def launched(vm, spec):
            launch(vm, spec)
            boots.append(vm.instance_id)

        async def wait_ready(vm, restored=False):
            return runtime._save(replace(vm, phase="ready")) if len(boots) > 1 else vm

        runtime._launch = launched
        runtime._wait_ready = wait_ready
        return runtime

    return made


@bounded
async def test_a_booting_record_with_no_process_ends_in_a_running_machine(
    tmp_path, monkeypatch
):
    boots = []
    rig = Rig(tmp_path / "db", runtime_of=firecracker(tmp_path, monkeypatch, boots))
    await rig.play(T.CREATE)
    assert (rig.machine().state, rig.operation().state) == (
        S.RUNNING,
        OpState.SUCCEEDED,
    )
    assert boots == [rig.machine().instance_id] * 2
    (listed,) = await rig.runtime.list_instances()
    assert (listed.instance_id, listed.phase) == (rig.machine().instance_id, "ready")


@pytest.mark.parametrize("loss", ["image", "disk"])
@bounded
async def test_retry_causes_are_logged_once_and_cleanup_keeps_the_start_reason(
    tmp_path, caplog, loss
):
    rig = Rig(tmp_path / "db")
    launch, destroy = rig.runtime.ensure_instance, rig.runtime.destroy_instance
    calls, removals = [], []

    async def refuse(spec):
        await launch(spec)
        rig.runtime.die(spec.instance_id)
        calls.append("disk full" if len(calls) != 1 else "agent unavailable")
        raise RuntimeUnavailable(calls[-1])

    async def cleanup(*args):
        removals.append(1)
        if len(removals) == 1:
            raise RuntimeUnavailable("cleanup unavailable")
        await destroy(*args)

    rig.runtime.ensure_instance, rig.runtime.destroy_instance = refuse, cleanup
    await rig.play(T.CREATE)
    assert rig.operation().error_message == "disk full"
    assert rig.machine().last_error_message.endswith("Cause: disk full")
    assert len(calls) > 3 and len(removals) == 2
    assert [r.getMessage() for r in caplog.records] == [
        "op_0 runtime failure: disk full", "op_0 runtime failure: agent unavailable",
        "op_0 gave up: disk full", "op_0 runtime failure: cleanup unavailable",
    ]
    if loss == "image":
        rig.runtime.ensure_instance, rig.runtime.destroy_instance = launch, destroy
        await rig.play(T.START)
        await rig.play(T.SUSPEND)
        await rig.runtime.remove_image("m_1")
        await rig.play(T.RESUME)
    else:
        await rig.runtime.remove_disk("m_1")
        await rig.tick()
    assert rig.machine().last_error_code == f"{loss}_missing"
    assert rig.machine().last_error_message == SAYS[rig.machine().last_error_code]


@pytest.mark.parametrize("cannot_exec", [False, True])
@bounded
async def test_firecracker_helper_failure_reaches_the_operation(
    tmp_path, monkeypatch, cannot_exec
):
    run = fc._run
    rig = Rig(tmp_path / "db", runtime_of=firecracker(tmp_path, monkeypatch, []))
    failed = Mock(return_value=Mock(
        returncode=1, stderr="warning\n" * 100 + "boot refused\n \n",
    ))
    if cannot_exec:
        failed.side_effect = OSError(errno.ENOEXEC, "Exec format error")
    monkeypatch.setattr(fc.subprocess, "run", failed)
    def only_jailer(*argv):
        if argv[0] == rig.runtime.jailer:
            run(*argv)
    monkeypatch.setattr(fc, "_run", only_jailer)
    await rig.play(T.CREATE)
    expected = ("/usr/bin/true: boot refused", "true: Exec format error")[cannot_exec]
    assert rig.operation().error_message == expected
