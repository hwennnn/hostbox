import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from rig import Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.orphans import kill_orphans
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import DockerRuntime

pytestmark = pytest.mark.usefixtures("users_written")

ROW = t.Exec(
    id="ex_1", machine_id="m_1", command="sleep 9", exit_code=None,
    timed_out=False, duration_ms=0, started_at=datetime(2026, 11, 6, tzinfo=UTC),
)  # fmt: skip


async def suspended_with_an_orphan(path):
    rig = Rig(path / "db")
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    with rig.store.records() as tx:
        tx.begin_exec(ROW)
    return rig


def open_rows(rig):
    with rig.store.transaction() as tx:
        return tx.open_execs()


@bounded
async def test_a_failed_kill_holds_the_resume_until_it_lands(tmp_path):
    rig = await suspended_with_an_orphan(tmp_path)
    rig.runtime.faults.fail_next = {"exec"}
    await rig.play(T.RESUME)
    assert [name for name, _ in rig.runtime.calls].count("exec") == 2
    assert open_rows(rig) == []
    assert rig.machine().state is S.RUNNING


@bounded
async def test_a_kill_that_never_lands_turns_the_resume_into_a_stop(tmp_path):
    rig = await suspended_with_an_orphan(tmp_path)

    async def no_answer(*_):
        raise RuntimeUnavailable("the guest does not answer")

    rig.runtime.exec = no_answer
    await rig.play(T.RESUME)
    assert rig.machine().state is S.STOPPED
    assert rig.operation().error_code is OpError.RESUME_FAILED


def engine_with_an_instance_from_before_the_env_label(machine_id):
    labels = {
        "hostbox.install": "ours", "hostbox.machine": machine_id,
        "hostbox.instance": "i_old", "hostbox.run": "r",
    }  # fmt: skip
    status = {
        "Status": "running", "OOMKilled": False, "ExitCode": 0,
        "StartedAt": "2026-11-06T00:00:00+00:00",
    }  # fmt: skip
    sent = []

    async def request(method, path, body=None, attach=False, timeout=None):
        if attach:
            reader = asyncio.StreamReader()
            reader.feed_eof()
            return reader, Mock()
        if path.endswith("/exec"):
            sent.append(body)
            return 201, {"Id": "e"}
        if path.startswith("/containers/json"):
            return 200, [{"Id": "c", "Labels": labels}]
        if path.startswith("/networks"):
            return 200, []
        if path.startswith("/containers/hostbox-egress"):
            return 404, {"message": "No such container"}
        if path == "/containers/c/json":
            network = {"NetworkMode": "none"}
            return 200, {"Id": "c", "State": status, "Config": {"Labels": labels},
                         "HostConfig": network}  # fmt: skip
        return 200, {"ExitCode": 0, "Running": False, "State": {"OOMKilled": False}}

    return AsyncMock(request=request), sent


@bounded
async def test_an_upgrade_still_kills_an_orphan_in_an_older_instance(tmp_path):
    rig = await suspended_with_an_orphan(tmp_path)
    engine, sent = engine_with_an_instance_from_before_the_env_label(ROW.machine_id)
    await kill_orphans(rig.store, DockerRuntime("ours", engine), open_rows(rig))
    assert open_rows(rig) == []
    assert sent[0]["Cmd"][-1] == ROW.id
