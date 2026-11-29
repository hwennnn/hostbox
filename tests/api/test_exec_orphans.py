import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import hostbox.engine.orphans as orphans
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.base import ExitStatus, InstanceSpec, InstanceStatus, NoNetwork
from hostbox.runtime.fake import Crashed, FakeRuntime
from hostbox.store.store import Store

ROW = t.Exec(
    id="ex_1", machine_id="m_gone", command="sleep 9", exit_code=None,
    timed_out=False, duration_ms=0, started_at=datetime(2026, 11, 6, tzinfo=UTC),
)  # fmt: skip


def state(path):
    runtime = FakeRuntime(Capabilities(True, False, False, False, 0), "ours")
    store = Store(path / "db")
    with store.records() as tx:
        tx.begin_exec(ROW)
    return SimpleNamespace(store=store, runtime=runtime)


def open_rows(store):
    with store.transaction() as tx:
        return tx.open_execs()


def sweep(given, rows):
    return orphans.kill_orphans(given.store, given.runtime, rows)


def spec(restore=False, instance_id="i_1"):
    return InstanceSpec(
        instance_id, "m_gone", "ours", "run", "digest", 1, 256, NoNetwork(), {}, restore
    )


async def suspended(runtime):
    await runtime.ensure_disk("m_gone", 1, None)
    await runtime.ensure_instance(spec())
    await runtime.suspend_instance("i_1")
    await runtime.destroy_instance("i_1")


def test_an_orphan_whose_instance_is_gone_closes_with_no_exec(tmp_path):
    given = state(tmp_path)
    asyncio.run(sweep(given, open_rows(given.store)))
    assert open_rows(given.store) == []
    with given.store.transaction() as tx:
        assert tx.execs("m_gone")[0].exit_code == 137
    assert "exec" not in [name for name, _ in given.runtime.calls]


def test_an_orphan_stays_open_until_the_runtime_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(orphans, "KILL_RETRY_SECONDS", 0.01)
    given = state(tmp_path)
    given.runtime.faults.unavailable = "the engine is down"

    async def scenario():
        killing = asyncio.create_task(sweep(given, [ROW]))
        await asyncio.sleep(0.05)
        assert [row.id for row in open_rows(given.store)] == ["ex_1"]
        given.runtime.faults.unavailable = None
        await asyncio.wait_for(killing, 5)

    asyncio.run(scenario())
    assert open_rows(given.store) == []


def test_a_kill_is_tried_again_until_it_says_nothing_is_left(tmp_path, monkeypatch):
    monkeypatch.setattr(orphans, "KILL_RETRY_SECONDS", 0.01)
    given = state(tmp_path)
    ended = [ExitStatus(124, None, True, False), ExitStatus(1, None, False, False)]
    ended += [ExitStatus(137, 9, False, False), ExitStatus(0, None, False, False)]

    class Guest:
        async def list_images(self):
            return []

        async def list_instances(self):
            return [InstanceStatus("i-a", "m_gone", "ready", None, ROW.started_at)]

        async def exec(self, instance_id, spec):
            assert spec.argv == orphans.kill_by_token("ex_1")
            return self

        async def wait(self):
            return ended.pop(0)

    given.runtime = Guest()
    asyncio.run(sweep(given, [ROW]))
    assert ended == []
    assert open_rows(given.store) == []


def test_an_orphan_closes_only_on_the_runtimes_word_with_its_exit_code(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(orphans, "KILL_RETRY_SECONDS", 0.01)
    given = state(tmp_path)
    said = [orphans.RuntimeUnavailable("still runs")] * 2 + [3]

    class Guest:
        async def list_images(self):
            return []

        async def list_instances(self):
            return [InstanceStatus("i-a", "m_gone", "ready", None, ROW.started_at)]

        async def end_orphan(self, instance_id, token):
            assert (instance_id, token) == ("i-a", "ex_1")
            answer = said.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    given.runtime = Guest()

    async def scenario():
        killing = asyncio.create_task(sweep(given, [ROW]))
        async with asyncio.timeout(5):
            while len(said) > 1 and not killing.done():
                await asyncio.sleep(0.01)
        assert [row.id for row in open_rows(given.store)] == ["ex_1"]
        await asyncio.wait_for(killing, 5)

    asyncio.run(scenario())
    with given.store.transaction() as tx:
        assert tx.execs("m_gone")[0].exit_code == 3


def test_an_orphan_in_an_image_ends_when_the_image_goes(tmp_path, monkeypatch):
    monkeypatch.setattr(orphans, "KILL_RETRY_SECONDS", 0.01)
    given = state(tmp_path)

    async def scenario():
        await suspended(given.runtime)
        killing = asyncio.create_task(sweep(given, [ROW]))
        await asyncio.sleep(0.05)
        assert [row.id for row in open_rows(given.store)] == ["ex_1"]
        await given.runtime.remove_image("m_gone")
        await asyncio.wait_for(killing, 5)

    asyncio.run(scenario())
    assert open_rows(given.store) == []


def test_an_orphan_in_a_paused_restore_stays_open(tmp_path):
    given = state(tmp_path)

    async def scenario():
        await suspended(given.runtime)
        given.runtime.faults.stop_restore = "removal"
        with pytest.raises(Crashed):
            await given.runtime.ensure_instance(spec(True, "i_2"))
        assert await given.runtime.list_images() == []
        assert not await orphans.kill_orphan(given.store, given.runtime, ROW)

    asyncio.run(scenario())
    assert [row.id for row in open_rows(given.store)] == ["ex_1"]
