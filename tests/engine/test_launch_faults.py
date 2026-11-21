import errno
import os
from unittest.mock import AsyncMock

import pytest
from rig import Rig, bounded
from test_docker_disk_faults import docker_rig

from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import ATTEMPT_SECONDS, BACKOFF_CAP_SECONDS
from hostbox.runtime import uid_claims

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
    claims = tmp_path / "run" / "uids"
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
    assert "run hostboxd as root" in said and rig.clock.naps == [1]
