import asyncio

from rig import Rig

from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T


def test_the_converger_keeps_no_task_for_a_machine_it_finished(tmp_path):
    async def scenario():
        rig = Rig(tmp_path / "hostbox.sqlite3")
        for id in ("m_1", "m_2"):
            await rig.play(T.CREATE, id)
            await rig.play(T.DELETE, id)
            assert rig.machine(id).state is S.DELETED
        await asyncio.sleep(0)
        assert rig.converger._tasks == {}

    asyncio.run(asyncio.wait_for(scenario(), 10))


def test_the_converger_keeps_no_image_lock_for_a_machine_at_rest(tmp_path):
    async def scenario():
        rig = Rig(tmp_path / "hostbox.sqlite3")
        for id in ("m_1", "m_2"):
            await rig.play(T.CREATE, id)
            await rig.play(T.DELETE, id)
        await rig.converger.drop_stray_image("m_3")
        await asyncio.sleep(0)
        assert rig.converger._images == {}

    asyncio.run(asyncio.wait_for(scenario(), 10))
