from contextlib import contextmanager
from time import monotonic, sleep

from test_exec_contract import listening, served

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.lifecycle import LOST_WITH_HOST
from hostbox.domain.types import Budget
from hostbox.runtime.fake import FakeRuntime


@contextmanager
def hostboxd(store, runtime, slots=5):
    def make(port):
        served(store, runtime, "sha256:b", port)  # gives the runtime its template
        budget = Budget(max_instances=slots, mem_budget_mib=4096, vcpu_budget=5)
        return create_app(store, runtime, Host(budget=budget), "hbo_t", port=port)

    with listening(make) as server:
        yield Client(server.url, "hbo_t")


def made(store, *bodies):
    runtime = FakeRuntime(
        Capabilities(True, False, False, False, 0), store.meta.install_id
    )
    with hostboxd(store, runtime) as client:
        machines = [client.settle(client.create(body), 60) for body in bodies]
        assert [m["state"] for m in machines] == ["running"] * len(bodies)
        stopped = client.create({"name": "rested", "startOnBoot": True})
        client.settle(client.act(client.settle(stopped, 60)["id"], "stop"), 60)
    return runtime, machines


def settled(client, id, seconds=10):
    deadline = monotonic() + seconds
    while (machine := client.machine(id))["operationId"] and monotonic() < deadline:
        sleep(0.05)
    return machine


def restarts(client, id):
    return [
        o for o in client.operations(id)
        if (o["type"], o["trigger"]) == ("start", "reconciler")
    ]  # fmt: skip


def test_the_setting_is_off_by_default_and_set_at_create_and_after(fake):
    client, id = fake.client, fake.machine["id"]
    assert fake.machine["startOnBoot"] is False
    assert client.update(id, {"startOnBoot": True})["startOnBoot"] is True
    assert client.machine(id)["startOnBoot"] is True
    made = client.create({"name": "b", "startOnBoot": True, "desiredState": "stopped"})
    assert client.settle(made, 60)["startOnBoot"] is True


def test_after_a_reboot_only_a_machine_set_to_start_runs_again(store):
    runtime, (keeps, plain) = made(
        store, {"name": "keeps", "startOnBoot": True}, {"name": "plain"}
    )
    with store.transaction() as tx:
        before = tx.machine(keeps["id"])
    runtime.lose_every_instance()
    with hostboxd(store, runtime) as client:
        again, rested = settled(client, keeps["id"]), settled(client, plain["id"])
        with store.transaction() as tx:
            after = tx.machine(keeps["id"])
        assert after.run_started_at > before.run_started_at
        assert after.ready_at > before.ready_at
        assert again["state"] == "running"
        assert again["runtime"]["instanceId"] != keeps["runtime"]["instanceId"]
        assert again["lastError"]["code"] == "instance_lost"
        assert [o["state"] for o in restarts(client, keeps["id"])] == ["succeeded"]
        assert (rested["state"], rested["lastError"]["code"]) == (
            "stopped", "instance_lost"
        )  # fmt: skip
        assert restarts(client, plain["id"]) == []
        owners = client.machine("rested")
        assert (owners["state"], owners["lastError"]) == ("stopped", None)
        assert restarts(client, "rested") == []
        ran = client.exec(keeps["id"], {"cmd": "echo hi"})
        assert ran["stdout"] == "hi\n"
        assert client.pool()["invariantViolations"] == 0


def test_an_engine_restart_under_a_running_hostboxd_starts_it_again(fake):
    client, id = fake.client, fake.machine["id"]
    client.update(id, {"startOnBoot": True})
    fake.runtime.lose_every_instance()
    client.reap()
    again = settled(client, id)
    assert (again["state"], again["lastError"]["code"]) == ("running", "instance_lost")
    assert len(restarts(client, id)) == 1


def test_one_guest_lost_alone_among_others_stays_stopped(fake):
    client, id = fake.client, fake.machine["id"]
    client.update(id, {"startOnBoot": True})
    other = client.settle(client.create({"name": "other", "startOnBoot": True}), 60)
    fake.runtime.die(fake.machine["runtime"]["instanceId"])
    client.reap()
    assert settled(client, id)["state"] == "stopped"
    assert restarts(client, id) == []
    assert client.machine(other["id"])["state"] == "running"


def test_with_no_slot_free_the_restart_says_why(store):
    runtime, (first, second) = made(
        store, {"name": "first", "startOnBoot": True},
        {"name": "second", "startOnBoot": True},
    )  # fmt: skip
    runtime.lose_every_instance()
    with hostboxd(store, runtime, slots=1) as client:
        a, b = settled(client, first["id"]), settled(client, second["id"])
        assert (a["state"], b["state"]) == ("running", "stopped")
        assert b["lastError"]["code"] == "start_failed"
        said = "not started again: machines waiting in the queue go first, though the "
        assert said in b["lastError"]["message"]
        assert b["lastError"]["message"].startswith(LOST_WITH_HOST)
        assert restarts(client, second["id"]) == []
        assert client.pool()["invariantViolations"] == 0
