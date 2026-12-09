import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from prometheus_client.parser import text_string_to_metric_families
from test_lifecycle_contract import code, serving
from test_queue import done, ended, machine_id, post, queued

from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.fake import COUNTER
from hostbox.store.store import Store

OPS = Path(__file__).parents[2] / "docs/spec/ops.md"


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def scrape(client):
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    families = text_string_to_metric_families(response.text)
    return {
        (sample.name, *sorted(sample.labels.items())): sample.value
        for family in families for sample in family.samples
    }  # fmt: skip


def read(client, name, **labels):
    return scrape(client).get((name, *sorted(labels.items())))


def test_metrics_are_the_ones_the_spec_lists(store):
    table = OPS.read_text().partition("## Metrics\n")[2].partition("###")[0]
    with serving(store) as client:
        text = client.get("/metrics").text
    assert set(re.findall(r"^# TYPE (\S+)", text, re.M)) == set(
        re.findall(r"`(hostbox_\w+)`", table)
    )


def test_entries_the_audit_trail_dropped_unwritten_are_counted(store):
    store.lost = 3
    with serving(store) as client:
        assert read(client, "hostbox_audit_lost_total") == 3


def test_gauges_say_what_the_pool_says(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "a"))
        queued(client, post(client, "b", priority="interactive"))
        ended(client, post(client, "c", desiredState="stopped"))
        pool, seen = client.get("/v1/pool").json(), scrape(client)
    assert seen["hostbox_slots_held",] == pool["slots"]["held"] == 1
    assert seen["hostbox_slot_mem_reserved_mib",] == pool["slots"]["memReservedMiB"]
    assert seen["hostbox_slot_mem_budget_mib",] == 2048
    assert seen["hostbox_queue_depth", ("priority", "interactive")] == 1
    assert seen["hostbox_queue_depth", ("priority", "batch")] == 0
    assert seen["hostbox_machines", ("state", "running")] == 1
    assert seen["hostbox_machines", ("state", "starting")] == 1
    assert seen["hostbox_machines", ("state", "stopped")] == 1
    assert ("hostbox_machines", ("state", "deleted")) not in seen
    assert seen["hostbox_orphan_disks",] == 0


def test_every_rule_has_a_counter_and_a_planted_violation_shows(store):
    with serving(store) as client:
        made = ended(client, post(client, "a", desiredState="stopped"))
        id = machine_id(store, made["id"])
        client.portal.call(client.app.state.runtime.remove_disk, id)
        client.post("/v1/admin/reap")
        seen = scrape(client)
    rules = {key[1][1] for key in seen if key[0] == "hostbox_invariant_violations"}
    assert rules == {f"I{n}" for n in range(1, 11)}
    assert seen["hostbox_invariant_violations", ("rule", "I8")] == 1
    assert sum(
        value for key, value in seen.items() if key[0] == "hostbox_invariant_violations"
    ) == 1  # fmt: skip


def test_an_operation_is_timed_when_it_ends(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        ended(client, post(client, "b", desiredState="stopped"))
        seen = scrape(client)
    create = ("outcome", "succeeded"), ("type", "create")
    assert seen["hostbox_operation_seconds_count", *create] == 2
    assert seen["hostbox_create_to_ready_seconds_count", ("template", "base")] == 1


def test_a_create_says_where_the_runtime_spent_its_time(store):
    with serving(store) as client:
        operation = done(client, post(client, "a"))
        seen = scrape(client)
    for step in ("disk", "launch"):
        assert seen["hostbox_runtime_step_seconds_count", ("step", step)] == 1
    assert [s["step"] for s in operation["steps"]] == ["disk", "launch"]
    assert all(s["ms"] >= 0 and "failed" not in s for s in operation["steps"])


def test_the_wait_in_the_queue_is_timed_when_a_slot_comes(store):
    with serving(store, slots=1) as client:
        first = post(client, "a")
        done(client, first)
        waiter = post(client, "b", priority="interactive")
        queued(client, waiter)
        assert read(
            client, "hostbox_queue_wait_seconds_count", priority="interactive"
        ) in (None, 0)  # fmt: skip
        client.post("/v1/machines/a/stop", json={})
        done(client, waiter)
        count = "hostbox_queue_wait_seconds_count"
        assert read(client, count, priority="interactive") == 1


def test_execs_are_counted_by_how_they_ended(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        for cmd in ("true", "exit 3"):
            assert client.post("/v1/machines/a/exec", json={"cmd": cmd}).is_success
        slow = {"cmd": COUNTER, "timeoutSeconds": 1}
        assert client.post("/v1/machines/a/exec", json=slow).json()["timedOut"]
        seen = scrape(client)
    assert seen["hostbox_execs_total", ("outcome", "ok")] == 1
    assert seen["hostbox_execs_total", ("outcome", "nonzero")] == 1
    assert seen["hostbox_execs_total", ("outcome", "timeout")] == 1
    assert seen["hostbox_exec_overhead_seconds_count",] == 3


def test_a_reconcile_is_timed_and_an_orphan_counted(store):
    with serving(store) as client:
        before = read(client, "hostbox_reconcile_seconds_count")
        client.post("/v1/admin/reap")
        assert read(client, "hostbox_reconcile_seconds_count") == before + 1
        assert read(client, "hostbox_orphan_instances_total") == 0


def sample(client):
    client.portal.call(client.app.state.sampler.tick)


def samples(client, machine, **asked):
    answer = client.get(f"/v1/machines/{machine}/metrics", params=asked)
    assert answer.status_code == 200, answer.text
    return answer.json()["samples"]


def test_a_running_machine_is_sampled_and_a_stopped_one_keeps_its_samples(store):
    with serving(store) as client:
        id = machine_id(store, done(client, post(client, "a", memMiB=512))["id"])
        ended(client, post(client, "idle", desiredState="stopped"))
        sample(client)
        sample(client)
        first, last = samples(client, "a")
        assert samples(client, "idle") == []
        assert set(last) == {
            "at", "memBytes", "memLimitBytes", "cpuSeconds", "pids", "diskUsedBytes",
        }  # fmt: skip
        assert first["at"] <= last["at"] and last["at"].endswith("Z")
        assert last["memLimitBytes"] == 512 * 2**20
        seen = scrape(client)
        assert seen["hostbox_instance_mem_bytes", ("machine", id)] == last["memBytes"]
        cpu = seen["hostbox_instance_cpu_seconds", ("machine", id)]
        assert cpu == last["cpuSeconds"]
        assert seen["hostbox_disk_used_bytes", ("machine", id)] == last["diskUsedBytes"]

        done(client, client.post("/v1/machines/a/stop", json={}).json()["id"])
        sample(client)
        assert len(samples(client, "a")) == 2
        assert ("hostbox_instance_mem_bytes", ("machine", id)) not in scrape(client)


def test_since_bounds_the_answer_and_a_day_old_sample_is_dropped(store):
    with serving(store) as client:
        id = machine_id(store, done(client, post(client, "a"))["id"])
        sample(client)
        kept = client.app.state.sampler.samples[id]
        now = kept[0].at
        for hours in (25, 2):
            kept.appendleft(replace(kept[0], at=now - timedelta(hours=hours)))
        assert len(samples(client, "a")) == 1
        assert len(samples(client, "a", since="3h")) == 2
        assert len(samples(client, "a", since="90m")) == 1
        sample(client)
        assert len(samples(client, "a", since="24h")) == 3


@pytest.mark.parametrize("since", ["x", "1d", "25h", "0h", "-1h", "86401s"])
def test_a_bad_since_is_refused(store, since):
    with serving(store) as client:
        done(client, post(client, "a"))
        answer = client.get("/v1/machines/a/metrics", params={"since": since})
        assert code(answer) == (400, "bad_request")


def test_a_machine_that_cannot_answer_does_not_stop_the_others(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        done(client, post(client, "b"))
        runtime = client.app.state.runtime
        with store.transaction() as tx:
            instances = {m.name: m.instance_id for m in tx.machines()}
        real = runtime.stats

        async def flaky(instance_id):
            if instance_id == instances["a"]:
                raise RuntimeUnavailable("gone")
            return await real(instance_id)

        runtime.stats = flaky
        sample(client)
        assert samples(client, "a") == []
        assert len(samples(client, "b")) == 1


def test_a_runtime_that_cannot_tell_gets_the_last_measured_disk(store):
    with serving(store) as client:
        id = machine_id(store, done(client, post(client, "a"))["id"])
        state, real = client.app.state, client.app.state.runtime.stats

        async def unsure(instance_id):
            return replace(await real(instance_id), disk_used_bytes=None)

        state.runtime.stats = unsure
        sample(client)
        state.reconciler.disk_use = {id: 7}
        sample(client)
        assert [s["diskUsedBytes"] for s in samples(client, "a")] == [None, 7]
