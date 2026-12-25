"""A resume whose image Firecracker refuses ends at once, on the stand-in: one
jail, one uid, both given back, and the image goes with the stop."""

import asyncio
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from test_microvm_net import ROOMY, SPEC, stubbed
from test_torn_image import kept

from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.lifecycle import request
from hostbox.domain.types import Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import Converger
from hostbox.runtime import base, uid_claims
from hostbox.store.store import Store

EPOCH = datetime(2026, 11, 6, tzinfo=UTC)
SUSPENDED = dict.fromkeys(f.name for f in fields(Machine)) | dict(
    id="m_1", name="sus", state=S.SUSPENDED, desired_state="suspended", revision=1,
    template_id="base", template_version="1", template_digest="sha256:b", vcpus=1,
    mem_mib=256, disk_gib=1, priority="batch", idle_action="stop", metadata={},
    idle_after_seconds=60, max_run_minutes=-1, egress_mode="none", egress_hosts=(),
    secrets=(), env={}, last_activity_at=EPOCH, created_at=EPOCH, updated_at=EPOCH,
    run_started_at=EPOCH, ready_at=EPOCH, start_on_boot=False,
)  # fmt: skip
REFUSED = httpx.Response(400, text='{"fault_message": "Please use uffd."}')
NO_ANSWER = httpx.ConnectError("connection refused")


def answering(runtime, monkeypatch, loads):
    async def answer(vm, method, path, body):
        said = loads.pop(0) if path == "/snapshot/load" else httpx.Response(204)
        if isinstance(said, Exception):
            raise said
        return said

    monkeypatch.setattr(runtime, "_request", answer)


async def resumed(converger):
    converger.kick("m_1")
    await converger.settle()


@pytest.mark.parametrize("loads, naps", [([REFUSED], []), ([NO_ANSWER, REFUSED], [1])],
                         ids=["refused", "no answer, then refused"])
def test_a_refused_load_ends_the_resume_at_once(
    tmp_path, wires, monkeypatch, loads, naps
):
    store, clock, made = Store(tmp_path / "db"), [EPOCH, []], []
    runtime = stubbed(store.meta.install_id, tmp_path, wires)
    answering(runtime, monkeypatch, attempts := list(loads))
    runtime._disk("m_1").touch()
    image, claim, launch = kept(runtime, "m_1"), uid_claims.claim, runtime._launch
    take = {"claim": claim, "jail": launch}
    for n, at, attr in (("claim", uid_claims, "claim"), ("jail", runtime, "_launch")):
        monkeypatch.setattr(at, attr, lambda *a, n=n: made.append(n) or take[n](*a))

    def now():
        clock[0] += timedelta(milliseconds=1)
        return clock[0]

    async def sleep(seconds):
        clock[1].append(seconds)
        clock[0] += timedelta(seconds=seconds)

    converger = Converger(store, runtime, ROOMY, now=now, sleep=sleep)
    caps, suspended = runtime.capabilities(), Machine(**SUSPENDED)
    row, operation = request(suspended, T.RESUME, caps, operation_id="op_1", now=EPOCH)
    with store.transaction() as tx:
        tx.insert_machine(row)
        tx.insert_operation(operation)
    asyncio.run(asyncio.wait_for(resumed(converger), 20))
    with store.transaction() as tx:
        machine, operation = tx.machine("m_1"), tx.operation("op_1")
    assert attempts == [] and clock[1] == naps
    assert made.count("claim") == made.count("jail") == len(loads)
    assert not list(uid_claims.CLAIMS.iterdir()) and not image.exists()
    assert runtime._vms() == [] and not runtime.locks
    assert machine.state is S.STOPPED and machine.last_error_code is Why.IMAGE_MISSING
    assert operation.error_code is OpError.RESUME_FAILED
    said = operation.error_message
    assert "removed" in said and "`hostbox start sus`" in said, said
    assert "Please use uffd." in said and said in machine.last_error_message
    store.close()


@pytest.mark.parametrize("load", [NO_ANSWER, httpx.Response(500, text="busy")],
                         ids=["no answer", "500"])
def test_a_load_that_may_pass_is_not_a_refusal(runtime, monkeypatch, load):
    answering(runtime, monkeypatch, [load])
    image = kept(runtime)
    with pytest.raises(base.RuntimeUnavailable) as raised:
        asyncio.run(runtime.ensure_instance(replace(SPEC, restore=True)))
    assert not isinstance(raised.value, base.ImageMissing) and image.exists()
