from contextlib import contextmanager

import pytest
from test_disk_budget import measure, using
from test_lifecycle_contract import code, finish, poll, serving

from hostbox.store.store import Store

CONFLICT = (409, "operation_conflict")


def run(client, machine, cmd):
    answer = client.post(f"/v1/machines/{machine}/exec", json={"cmd": cmd})
    assert answer.status_code == 200, answer.text
    return answer.json()["stdout"]


def turn(client, machine, action):
    finish(client, client.post(f"/v1/machines/{machine}/{action}", json={}))


def make(client, name="src", **body):
    made = client.post("/v1/machines", json={"name": name} | body)
    return finish(client, made)["id"]


def stopped_with_a_file(client, name="src", **body):
    id = make(client, name, **body)
    run(client, id, "echo first > /data/file")
    turn(client, id, "stop")
    return id


def asked(client, machine, name="saved"):
    return client.post(f"/v1/machines/{machine}/snapshots", json={"name": name})


def save(client, machine, name="saved"):
    answer = asked(client, machine, name)
    assert answer.status_code == 202, answer.text
    assert answer.json()["type"] == "snapshot"
    id = answer.json()["snapshotId"]
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")
    return id


def remove(client, ref, confirm=None):
    headers = {"X-Confirm-Delete": confirm or ref}
    return client.delete(f"/v1/snapshots/{ref}", headers=headers)


@contextmanager
def held(client):
    """Nothing is converged inside, so an accepted operation stays where it is."""
    converger = client.app.state.converger
    real = converger.kick
    converger.kick = lambda _: None
    yield
    converger.kick = real


def kick(client, machine):
    client.portal.call(client.app.state.converger.kick, machine)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def client(store):
    with serving(store) as client:
        yield client


def test_snapshot_needs_stopped(client):
    id = make(client)
    refused = asked(client, id)
    assert code(refused) == (409, "machine_not_stopped")
    assert "stop it first" in refused.text
    assert client.get("/v1/snapshots").json() == {"snapshots": []}
    turn(client, id, "stop")
    client.app.state.runtime._host.disks[id].files["/data/x"] = bytes(1000)
    saved = client.get(f"/v1/snapshots/{save(client, id)}").json()
    assert saved["name"] == "saved"
    assert saved["state"] == "ready"
    assert saved["machineId"] == id
    assert saved["template"] == {"id": "base", "version": "2"}
    assert saved["sizeBytes"] == 1000
    assert client.get("/v1/snapshots/saved").json() == saved
    assert client.get("/v1/snapshots").json() == {"snapshots": [saved]}


def test_machine_from_snapshot_has_the_files(client):
    source = stopped_with_a_file(client, templateId="base@1")
    saved = save(client, source)
    turn(client, source, "start")
    run(client, source, "echo second > /data/file")
    by_id = make(client, "by-id", snapshotId=saved)
    by_name = make(client, "by-name", snapshotId="saved", templateId="base")
    assert run(client, by_id, "cat /data/file") == "first\n"
    assert run(client, by_name, "cat /data/file") == "first\n"
    assert run(client, source, "cat /data/file") == "second\n"
    made = client.get(f"/v1/machines/{by_name}").json()
    assert made["snapshotId"] == saved
    assert made["template"]["version"] == "2"
    assert client.get(f"/v1/machines/{by_id}").json()["template"]["version"] == "1"


def test_deleting_source_keeps_snapshot(client):
    source = stopped_with_a_file(client)
    saved = save(client, source)
    gone = client.delete(f"/v1/machines/{source}", headers={"X-Confirm-Delete": "src"})
    poll(client, gone.json()["id"], lambda op: op["state"] == "succeeded")
    assert client.get(f"/v1/snapshots/{saved}").json()["state"] == "ready"
    copy = make(client, "copy", snapshotId=saved)
    assert run(client, copy, "cat /data/file") == "first\n"


def test_two_machines_take_turns_on_one_slot_and_keep_their_files(tmp_path):
    store = Store(tmp_path / "db")
    with serving(store, slots=1) as client:
        ids = {}
        for name in ("one", "two"):
            ids[name] = make(client, name)
            run(client, ids[name], f"echo {name} > /data/file")
            turn(client, ids[name], "stop")
        for name in ("one", "two", "one"):
            turn(client, ids[name], "start")
            assert run(client, ids[name], "cat /data/file") == f"{name}\n"
            turn(client, ids[name], "stop")
    store.close()


def test_a_machine_outlives_the_snapshot_it_was_made_from(client):
    saved = save(client, stopped_with_a_file(client))
    copy = make(client, "copy", snapshotId=saved)
    assert remove(client, saved).json() == {"deleted": True}
    assert code(client.get(f"/v1/snapshots/{saved}")) == (404, "not_found")
    assert run(client, copy, "cat /data/file") == "first\n"
    assert client.app.state.runtime._host.snapshots == {}
    assert save(client, stopped_with_a_file(client, "next")) != saved


def test_a_delete_names_what_it_deletes(client):
    saved = save(client, stopped_with_a_file(client))
    bare = client.delete(f"/v1/snapshots/{saved}")
    assert code(bare) == (409, "delete_confirmation_required")
    assert code(remove(client, saved, "other")) == (409, "delete_confirmation_required")
    assert remove(client, "saved", saved).status_code == 200
    assert code(remove(client, "saved")) == (404, "not_found")


def test_a_snapshot_still_saving_can_be_neither_deleted_nor_used(client):
    source = stopped_with_a_file(client)
    with held(client):
        operation = asked(client, source).json()
    saved = client.get(f"/v1/snapshots/{operation['snapshotId']}").json()
    assert saved["state"] == "saving"
    for refused in (
        remove(client, saved["id"]),
        client.post("/v1/machines", json={"snapshotId": saved["id"]}),
    ):
        assert code(refused) == CONFLICT
        assert refused.json()["error"]["retryable"] is True
        assert refused.json()["error"]["operationId"] == operation["id"]
    kick(client, source)
    poll(client, operation["id"], lambda op: op["state"] == "succeeded")
    assert remove(client, saved["id"]).status_code == 200


def test_a_snapshot_waits_for_a_machine_still_copying_it(client):
    saved = save(client, stopped_with_a_file(client))
    with held(client):
        made = client.post("/v1/machines", json={"snapshotId": saved}).json()
    refused = remove(client, saved)
    assert code(refused) == CONFLICT
    assert refused.json()["error"]["operationId"] == made["id"]
    kick(client, made["machineId"])
    poll(client, made["id"], lambda op: op["state"] == "succeeded")
    assert remove(client, saved).status_code == 200


def test_a_snapshot_going_away_cannot_be_used(client):
    saved = save(client, stopped_with_a_file(client))
    client.app.state.runtime.faults.unavailable = "engine down"
    assert remove(client, saved).status_code == 200
    assert client.get(f"/v1/snapshots/{saved}").json()["state"] == "deleting"
    refused = client.post("/v1/machines", json={"snapshotId": saved})
    assert code(refused) == CONFLICT
    assert refused.json()["error"]["retryable"] is False
    assert remove(client, saved).status_code == 200
    client.app.state.runtime.faults.unavailable = None
    assert remove(client, saved).status_code == 200
    assert code(client.get(f"/v1/snapshots/{saved}")) == (404, "not_found")


def test_a_second_snapshot_at_once_is_a_conflict(client):
    source = stopped_with_a_file(client)
    with held(client):
        first = asked(client, source).json()
        second = asked(client, source, "other")
        start = client.post(f"/v1/machines/{source}/start", json={})
    kick(client, source)
    assert code(second) == CONFLICT
    assert second.json()["error"]["operationId"] == first["id"]
    assert code(start) == CONFLICT


def test_a_name_is_used_once(client):
    source = stopped_with_a_file(client)
    save(client, source)
    assert code(asked(client, source)) == (409, "name_taken")
    assert client.get(f"/v1/machines/{source}").json()["operationId"] is None
    assert code(asked(client, source, "NOT A NAME")) == (400, "bad_request")
    assert code(client.post(f"/v1/machines/{source}/snapshots", json={})) == (
        400, "bad_request",
    )  # fmt: skip


def test_an_unknown_snapshot_is_not_found(client):
    assert code(client.get("/v1/snapshots/nope")) == (404, "not_found")
    assert code(remove(client, "nope")) == (404, "not_found")
    made = client.post("/v1/machines", json={"snapshotId": "nope"})
    assert code(made) == (404, "not_found")
    assert code(asked(client, "nope")) == (404, "not_found")


def test_a_repeated_key_saves_once(client):
    source = stopped_with_a_file(client)
    headers = {"Idempotency-Key": "same"}
    body = {"name": "saved"}
    path = f"/v1/machines/{source}/snapshots"
    first = client.post(path, json=body, headers=headers)
    assert client.post(path, json=body, headers=headers).json() == first.json()
    assert len(client.get("/v1/snapshots").json()["snapshots"]) == 1


def test_a_spent_disk_budget_refuses_a_snapshot(store):
    with serving(store, disk_budget_gib=1) as client:
        source = stopped_with_a_file(client, persistentDiskGiB=1)
        using(client.app.state.runtime, 2 * 2**30)
        measure(client)
        refused = asked(client, source)
    assert code(refused) == (429, "quota_exceeded")
    assert "disk budget" in refused.text


def disk(client, machine):
    return client.get(f"/v1/machines/{machine}").json()["spec"]["persistentDiskGiB"]


def test_a_machine_takes_its_disk_size_from_the_snapshot(client):
    source = stopped_with_a_file(client, persistentDiskGiB=8)
    saved = save(client, source)
    assert client.get(f"/v1/snapshots/{saved}").json()["persistentDiskGiB"] == 8
    confirm = {"X-Confirm-Delete": source}
    finish(client, client.delete(f"/v1/machines/{source}", headers=confirm))
    assert disk(client, make(client, "same", snapshotId=saved)) == 8
    larger = make(client, "larger", snapshotId=saved, persistentDiskGiB=9)
    assert disk(client, larger) == 9


def test_a_small_snapshot_does_not_grow_to_the_default(client):
    saved = save(client, stopped_with_a_file(client, persistentDiskGiB=2))
    assert disk(client, make(client, "same", snapshotId=saved)) == 2


def test_a_disk_smaller_than_the_snapshot_is_refused(client):
    saved = save(client, stopped_with_a_file(client, persistentDiskGiB=8))
    body = {"name": "small", "snapshotId": saved, "persistentDiskGiB": 7}
    refused = client.post("/v1/machines", json=body)
    assert code(refused) == (400, "bad_request")
    assert "persistentDiskGiB" in refused.json()["error"]["message"]
    names = [m["name"] for m in client.get("/v1/machines").json()["machines"]]
    assert "small" not in names


def take_copy(runtime, saved, how):
    """Another tool removed the copy and the seal, or the copy alone."""
    if how == "copy":
        runtime._host.hollow[saved] = 0
        return lambda: runtime._host.hollow.pop(saved)
    copy = runtime._host.snapshots.pop(saved)
    return lambda: runtime._host.snapshots.setdefault(saved, copy)


@pytest.mark.parametrize("how", ["copy", "both"])
def test_a_snapshot_whose_copy_is_gone_says_so_until_it_is_listed_again(client, how):
    saved = save(client, stopped_with_a_file(client))
    put_back = take_copy(client.app.state.runtime, saved, how)
    assert client.post("/v1/admin/reap").status_code == 200
    assert client.get(f"/v1/snapshots/{saved}").json()["state"] == "missing"
    assert client.get("/v1/snapshots").json()["snapshots"][0]["state"] == "missing"
    put_back()
    assert client.post("/v1/admin/reap").status_code == 200
    assert client.get(f"/v1/snapshots/{saved}").json()["state"] == "ready"


def test_a_listing_that_fails_keeps_what_the_last_tick_found(client):
    runtime = client.app.state.runtime
    saved = save(client, stopped_with_a_file(client))
    put_back = take_copy(runtime, saved, "copy")
    steps = ((lambda: None, "ready", "missing"), (put_back, "missing", "ready"))
    for change, kept, found in steps:
        change()
        runtime.faults.fail_next.add("list_snapshots")
        assert client.post("/v1/admin/reap").status_code == 503
        assert client.get(f"/v1/snapshots/{saved}").json()["state"] == kept
        assert client.post("/v1/admin/reap").status_code == 200
        assert client.get(f"/v1/snapshots/{saved}").json()["state"] == found
