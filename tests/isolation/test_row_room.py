"""Row 7 is decided up front, in one place, whether the pool can hold its machines:
the suite and hostbox doctor --isolation skip it in the same words, before it makes
any machine."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from test_attacks import contained

from hostbox.api.app import create_app
from hostbox.cli.doctor import tried
from hostbox.daemon import FAKE_TEMPLATE, host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.isolation.lab import Lab, crowd_room
from hostbox.isolation.microvm import MICROVM
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

GIB = 2**30
BASE, COPY = {"id": "base", "bytes": 3 * GIB}, {"id": "isolation", "bytes": GIB // 2}


def client(kind="firecracker", budget=8, slots=16, limit=True, held=0):
    found = Mock()
    found.host.return_value = {
        "runtime": {"kind": kind}, "pool": {"maxInstances": slots},
        "capabilities": {"diskLimit": limit}, "limits": {"diskBudgetGiB": budget},
        "installId": "i",
    }  # fmt: skip
    answers = {"/v1/pool": {"disk": {"heldGiB": held}},
               "/v1/templates": {"templates": [BASE, COPY]}}  # fmt: skip
    found.request.side_effect = lambda method, path, **_: answers[path]
    return found


def test_row_7_needs_a_gib_for_each_machine_beside_the_suites_copy_of_base():
    assert crowd_room(client(budget=8), 4) is None
    said = crowd_room(client(budget=7), 4)
    assert said == (
        "its 7 machines, a neighbour, an attacker, a crowd of 4, and a third, need "
        "7 GiB, and the disk budget of 7 GiB has 6.5 GiB free: disks and snapshots "
        "hold 0 GiB, and template roots 0.5 GiB"
    )


def test_what_the_pool_says_is_held_counts():
    assert "disks and snapshots hold 4 GiB" in crowd_room(client(budget=11, held=4), 4)
    assert crowd_room(client(budget=11, held=2), 4) is None


def test_an_own_token_counts_the_disks_another_caller_holds(tmp_path):
    """Review: an `own` token lists only its own machines, so a count from its list
    said there was room, and row 7's third machine was refused after the spin."""
    store = Store(tmp_path / "db")
    caps = Capabilities(False, False, True, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(FAKE_TEMPLATE,))
    host = host_from({"limits": {"disk_budget_gib": 8}, "pool": {
        "max_instances": 16, "mem_budget_mib": 8192, "vcpu_budget": 16}})
    owner = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
    with TestClient(create_app(store, runtime, host, "hbo_t"), headers=owner) as api:
        made = api.post("/v1/machines", headers={"Idempotency-Key": "k"}, json={
            "name": "other", "desiredState": "stopped", "persistentDiskGiB": 2})
        assert made.status_code == 202, made.text
        body = {"name": "agent", "scope": "own", "maxMachines": 16}
        token = api.post("/v1/admin/tokens", json=body).json()["token"]
        agent = Mock(host=lambda: api.get("/v1/host", headers=bearer(token)).json())
        agent.request.side_effect = lambda m, path, **_: api.request(
            m, path, headers=bearer(token)).json()
        assert "the disk budget of 8 GiB has 6.0 GiB free" in crowd_room(agent, 4)
    store.close()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_only_firecracker_counts_template_roots_and_no_limit_counts_nothing():
    assert crowd_room(client("docker", budget=7), 4) is None
    assert crowd_room(client(budget=1, limit=False), 4) is None


def test_a_pool_with_too_few_slots_says_so():
    assert crowd_room(client(slots=6), 4) == (
        "its 7 machines, a neighbour, an attacker, a crowd of 4, and a third, need "
        "7 slots, and the pool holds 6"
    )


def test_the_suite_and_doctor_skip_row_7_in_the_same_words_making_no_machine():
    short = client(budget=7)
    with pytest.raises(pytest.skip.Exception) as skipped:
        contained(Lab(short, crowd=4), "cpu_spin")
    row = tried(Lab(short, crowd=4), MICROVM["cpu_spin"])
    assert row["verdict"] == "skipped"
    assert str(skipped.value.msg) == row["said"]
    assert row["said"].startswith("no room for its machines: its 7 machines")
    short.create.assert_not_called()
