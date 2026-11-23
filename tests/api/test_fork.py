import pytest
from test_agent_tokens import mint, said
from test_lifecycle_contract import code, poll, serving
from test_snapshots import held, make, run, stopped_with_a_file, turn

from hostbox.store.store import Store


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "db")
    with serving(store) as client:
        yield client
    store.close()


def fork(client, machine, **body):
    return client.post(f"/v1/machines/{machine}/fork", json=body)


def settled(client, answer):
    assert answer.status_code == 202, answer.text
    done = lambda op: op["state"] in ("succeeded", "failed")  # noqa: E731
    return [poll(client, op["id"], done) for op in answer.json()["operations"]]


def snapshot_rows(client):
    client.portal.call(client.app.state.reconciler.sweep_snapshots)
    with client.app.state.store.transaction() as tx:
        return tx.snapshots()


def test_a_fork_makes_stopped_machines_with_the_disk_and_keeps_no_snapshot(client):
    parent = stopped_with_a_file(client)
    answer = fork(client, parent, name="kid", count=3)
    assert answer.json()["copyOnWrite"] is False
    ended = settled(client, answer)
    assert [op["type"] for op in ended] == ["create"] * 3
    assert [op["state"] for op in ended] == ["succeeded"] * 3
    made = [op["machine"] for op in ended]
    assert [m["name"] for m in made] == ["kid-1", "kid-2", "kid-3"]
    assert {m["state"] for m in made} == {"stopped"}
    assert snapshot_rows(client) == []
    assert client.get("/v1/snapshots").json() == {"snapshots": []}
    turn(client, parent, "start")
    run(client, parent, "echo second > /data/file")
    for kid in made:
        turn(client, kid["id"], "start")
        assert run(client, kid["id"], "cat /data/file") == "first\n"


def test_a_fork_of_a_running_machine_is_refused_and_makes_nothing(client):
    parent = make(client)
    refused = fork(client, parent, name="kid", count=2)
    assert code(refused) == (409, "machine_not_stopped")
    names = [m["name"] for m in client.get("/v1/machines").json()["machines"]]
    assert names == ["src"]
    assert snapshot_rows(client) == []


def test_a_fork_whose_name_is_taken_makes_nothing(client):
    parent = stopped_with_a_file(client)
    make(client, "kid-2", desiredState="stopped")
    assert code(fork(client, parent, name="kid", count=2)) == (409, "name_taken")
    assert len(client.get("/v1/machines").json()["machines"]) == 2
    assert snapshot_rows(client) == []
    assert client.get(f"/v1/machines/{parent}").json()["operationId"] is None


@pytest.mark.parametrize("body", [{"name": "k", "count": 6}, {"name": "k", "count": 0},
                                  {"count": 2}, {"name": "k" * 62}])  # fmt: skip
def test_a_fork_takes_one_to_five_and_a_name_with_room_for_the_number(client, body):
    parent = stopped_with_a_file(client)
    assert code(fork(client, parent, **body)) == (400, "bad_request")


def test_the_host_reports_copy_on_write(client):
    assert client.get("/v1/host").json()["capabilities"]["copyOnWrite"] is False


def test_an_own_tokens_fork_counts_against_its_machine_limit(fake):
    agent = mint(fake, "a", limit=4)
    agent.settle(agent.create({"name": "src", "desiredState": "stopped"}))
    over = agent._http.post(
        "/v1/machines/src/fork", json={"name": "kid", "count": 4},
        headers={"Idempotency-Key": "over"},
    )  # fmt: skip
    assert said(over) == (429, "quota_exceeded")
    answer = agent.fork("src", "kid", 3)
    made = [agent.settle(op) for op in answer["operations"]]
    assert [m["tokenId"] for m in made] == ["tok_a"] * 3
    assert len(agent.machines()) == 4
    with fake.store.transaction() as tx:
        assert tx.count_machines_of("tok_a") == 4


def test_a_fork_whose_machines_are_deleted_while_it_saves_keeps_no_snapshot(client):
    parent = stopped_with_a_file(client)
    with held(client):
        assert fork(client, parent, name="kid", count=2).status_code == 202
        for name in ("kid-1", "kid-2"):
            gone = client.delete(
                f"/v1/machines/{name}", headers={"X-Confirm-Delete": name}
            )  # fmt: skip
            assert gone.status_code == 202, gone.text
    converger = client.app.state.converger
    for name in ("kid-1", "kid-2", "src"):
        id = client.get(f"/v1/machines/{name}").json()["id"]
        client.portal.call(converger.kick, id)
        client.portal.call(converger.settle)
    states = {name: client.get(f"/v1/machines/{name}").json()["state"]
              for name in ("src", "kid-1", "kid-2")}  # fmt: skip
    assert states == {"src": "stopped", "kid-1": "deleted", "kid-2": "deleted"}
    assert snapshot_rows(client) == []


def test_a_forks_snapshot_is_not_shown_once_its_last_create_ends(client):
    """The removal is held back, so the listing comes before it on every host."""
    parent = stopped_with_a_file(client)
    client.app.state.converger.snapshot_retired = lambda: None
    ended = settled(client, fork(client, parent, name="kid", count=2))
    assert [op["state"] for op in ended] == ["succeeded"] * 2
    with client.app.state.store.transaction() as tx:
        (row,) = tx.snapshots()
    assert (row.name, row.state) == (row.id, "deleting")
    assert client.get("/v1/snapshots").json() == {"snapshots": []}
    assert code(client.get(f"/v1/snapshots/{row.id}")) == (404, "not_found")
    assert snapshot_rows(client) == []


def test_a_forks_snapshot_that_cannot_be_removed_is_shown_again(client):
    """It holds disk, so the owner must be able to see it and ask again."""
    from hostbox.runtime import base

    parent = stopped_with_a_file(client)
    state = client.app.state
    real = state.runtime.remove_snapshot

    async def broken(id):
        raise base.RuntimeUnavailable("the engine is away")

    state.runtime.remove_snapshot = broken
    settled(client, fork(client, parent, name="kid", count=1))
    (row,) = snapshot_rows(client)
    listed = client.get("/v1/snapshots").json()["snapshots"]
    assert [(s["id"], s["state"]) for s in listed] == [(row.id, "deleting")]
    assert client.get(f"/v1/snapshots/{row.id}").status_code == 200
    state.runtime.remove_snapshot = real
    assert snapshot_rows(client) == []
    assert client.get("/v1/snapshots").json() == {"snapshots": []}
