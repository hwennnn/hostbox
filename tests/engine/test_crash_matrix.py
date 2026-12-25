import asyncio
from contextlib import suppress
from dataclasses import replace
from itertools import count, product

import pytest
from rig import ROOMY, Rig

from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.runtime.fake import Crashed

UP = (T.CREATE, {"want": Want.RUNNING})
DOWN = (T.CREATE, {"want": Want.STOPPED})
ASLEEP = [UP, (T.SUSPEND, {})]
EVERY_RUNTIME = {
    "create": [DOWN],
    "create-then-start": [UP],
    "start": [DOWN, (T.START, {})],
    "stop": [UP, (T.STOP, {})],
    "delete-stopped": [DOWN, (T.DELETE, {})],
    "delete-running": [UP, (T.DELETE, {})],
}
NEEDS_SUSPEND = {
    "suspend": ASLEEP,
    "resume": [*ASLEEP, (T.RESUME, {})],
    "delete-suspended": [*ASLEEP, (T.DELETE, {})],
}
MATRIX = [
    *[pytest.param(s, True, id=k) for k, s in (EVERY_RUNTIME | NEEDS_SUSPEND).items()],
    *[pytest.param(s, False, id=f"{k}-docker") for k, s in EVERY_RUNTIME.items()],
]


class CrashingLog(list):
    def __init__(self, faults, nth, before_effect):
        self.faults, self.left, self.before_effect = faults, nth, before_effect

    def append(self, call):
        super().append(call)
        self.left -= 1
        if self.left == 0 and self.before_effect:
            raise Crashed(call[0])
        if self.left == 0:
            self.faults.crash_after.add(call[0])


async def end_state(rig):
    machine, operation = rig.machine(), rig.operation()
    return dict(
        machine=(machine.state, machine.desired_state, machine.last_error_code),
        holds_slot=machine.instance_id is not None,
        operation=(operation.type, operation.state, operation.error_code),
        instances=[(i.machine_id, i.phase) for i in await rig.runtime.list_instances()],
        disks=await rig.runtime.list_disks(),
        images=[i.machine_id for i in await rig.runtime.list_images()],
    )


async def run(path, script, suspend, *crashes):
    rig = Rig(path, suspend)
    *before, (last, last_options) = script
    for kind, options in before:
        await rig.play(kind, **options)
    rig.runtime.calls = []
    rig.ask(last, **last_options)
    crashed = 0
    for nth, before_effect in crashes:
        rig.runtime.calls = CrashingLog(rig.runtime.faults, nth, before_effect)
        with suppress(Crashed):
            await rig.converger.settle()
            break
        crashed += 1
        await rig.check_rules()
        rig.restart()
    await rig.converger.settle()
    names = [name for name, _ in rig.runtime.calls]
    rig.runtime.calls = []
    await rig.check_rules()
    return await end_state(rig), names, crashed


@pytest.mark.parametrize("script, suspend", MATRIX)
def test_converges_after_crash_at_every_step(tmp_path, script, suspend):
    expected, calls, _ = asyncio.run(run(tmp_path / "clean.db", script, suspend))
    for (nth, name), before in product(enumerate(calls, 1), (True, False)):
        path = tmp_path / f"crash-{nth}-{before}.sqlite3"
        ended, _, crashed = asyncio.run(run(path, script, suspend, (nth, before)))
        assert crashed == 1, f"no crash at call {nth}"
        assert ended == expected, f"crash at call {nth}, {name}, before={before}"


@pytest.mark.parametrize("name", [*EVERY_RUNTIME, *NEEDS_SUSPEND])
def test_converges_after_a_second_crash_during_recovery(tmp_path, name):
    script, suspend = (EVERY_RUNTIME | NEEDS_SUSPEND)[name], True
    expected, calls, _ = asyncio.run(run(tmp_path / "clean.db", script, suspend))
    for nth, first, second in product(range(1, len(calls) + 1), *[(True, False)] * 2):
        for mth in count(1):
            path = tmp_path / f"crash-{nth}-{first}-{mth}-{second}.sqlite3"
            crashes = (nth, first), (mth, second)
            ended, _, crashed = asyncio.run(run(path, script, suspend, *crashes))
            assert ended == expected, f"crashes {crashes}"
            if crashed < 2:
                break


def test_delete_replaces_a_wait_for_a_slot(tmp_path):
    async def scenario():
        rig = Rig(tmp_path / "hostbox.sqlite3", budget=replace(ROOMY, max_instances=1))
        await rig.play(T.CREATE)
        rig.ask(T.CREATE, "m_2")
        while rig.operation().phase != "waiting_for_slot":
            await asyncio.sleep(0)
        await rig.play(T.DELETE, "m_2")
        assert rig.machine("m_2").state is S.DELETED
        assert rig.operation("op_1").error_code is OpError.SUPERSEDED
        await rig.check_rules()

    asyncio.run(asyncio.wait_for(scenario(), 10))
