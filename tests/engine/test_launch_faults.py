import asyncio
import errno
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from rig import Rig, bounded
from test_docker_disk_faults import docker_rig

from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import ATTEMPT_SECONDS, BACKOFF_CAP_SECONDS
from hostbox.runtime import base, uid_claims

BOUND = ATTEMPT_SECONDS + BACKOFF_CAP_SECONDS


def ended(rig, machine_state):
    operation = rig.operation()
    assert operation.state is OpState.FAILED, operation
    assert rig.machine().state is machine_state
    assert rig.machine().last_error_message.endswith(operation.error_message)
    return operation.error_message


@bounded
async def test_a_disk_step_that_raises_what_no_runtime_names_still_ends(tmp_path):
    rig = Rig(tmp_path / "db")
    rig.runtime.ensure_disk = AsyncMock(side_effect=ValueError("bad label"))
    await rig.play(T.CREATE)
    assert ended(rig, S.ERROR) == "ValueError: bad label"
    assert len(rig.clock.naps) > 1 and sum(rig.clock.naps) < BOUND


@bounded
async def test_a_launch_the_host_refuses_gives_up_at_once(tmp_path):
    rig = Rig(tmp_path / "db")
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    denied = PermissionError(errno.EACCES, "Permission denied", "/run/hostbox/uids")
    rig.runtime.ensure_instance = AsyncMock(side_effect=denied)
    await rig.play(T.START)
    assert "Permission denied: '/run/hostbox/uids'" in ended(rig, S.STOPPED)
    assert rig.clock.naps == [1] and rig.slots() == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any folder")
@bounded
async def test_a_create_that_cannot_claim_a_uid_fails_and_says_what_to_do(
    tmp_path, monkeypatch
):
    # Keep the recovery advice within the 300-character diagnostic on long TMPDIRs.
    monkeypatch.chdir(tmp_path)
    claims = Path("run/uids")
    claims.mkdir(parents=True)
    claims.chmod(0o500)
    monkeypatch.setattr(uid_claims, "CLAIMS", claims)
    rig, _ = docker_rig(tmp_path)
    try:
        await rig.play(T.CREATE)
    finally:
        claims.chmod(0o700)
    said = ended(rig, S.ERROR)
    assert f"uid {os.geteuid()} cannot write {claims}" in said
    assert "Leave them in place" in said
    assert "host administrator to check the installed service and permissions" in said
    assert "run hostboxd as root" not in said and rig.clock.naps == [1]


@bounded
async def test_a_failed_launch_attempt_counts_in_the_split(tmp_path):
    rig, attempts = Rig(tmp_path / "db"), []
    launch = rig.runtime.ensure_instance

    async def fails_once(spec):
        attempts.append(spec)
        base.step("boot")
        await asyncio.sleep(0.02)
        if len(attempts) == 1:
            raise base.RuntimeUnavailable("boot failed part way")
        return await launch(spec)

    rig.runtime.ensure_instance = fails_once
    await rig.play(T.CREATE)
    launches = [s for s in rig.operation().steps if s["step"] == "boot"]
    assert [s.get("failed", False) for s in launches] == [True, False]
    assert all(s["ms"] >= 20 for s in launches)
    sums = {s.labels["step"]: s.value for f in rig.converger.metrics.runtime_step
            .collect() for s in f.samples if s.name.endswith("_sum")}  # fmt: skip
    assert sums["boot"] >= 0.04


@bounded
async def test_a_stale_commit_keeps_its_steps_for_the_retry(tmp_path):
    rig, raced = Rig(tmp_path / "db"), []
    commit, write = rig.converger._commit, rig.store.write
    row = lambda tx: replace(tx.machine("m_1"), metadata={"a": "b"})  # noqa: E731

    async def behind_another_write(read, step, saved=None):
        if step.operation.state is OpState.SUCCEEDED and not raced:
            raced.append(await write(lambda tx: tx.write_machine(row(tx))))
        return await commit(read, step, saved)

    rig.converger._commit = behind_another_write
    await rig.play(T.CREATE)
    assert raced and rig.operation().state is OpState.SUCCEEDED
    assert [s["step"] for s in rig.operation().steps] == ["disk", "launch"]
    assert rig.converger._steps == {}


@bounded
async def test_creates_a_delete_supersedes_leave_no_steps_behind(tmp_path):
    rig = Rig(tmp_path / "db")
    launch = rig.runtime.ensure_instance

    async def superseded(spec):
        status = await launch(spec)
        rig.ask(T.DELETE, id=spec.machine_id)
        return status

    rig.runtime.ensure_instance = superseded
    for n in range(20):
        await rig.play(T.CREATE, id=f"m_{n}")
    assert rig.converger._steps == {}
    creates = [rig.operation(f"op_{2 * n}") for n in range(20)]
    assert {o.error_code for o in creates} == {"superseded"}
    assert all([s["step"] for s in o.steps] == ["disk", "launch"] for o in creates)
