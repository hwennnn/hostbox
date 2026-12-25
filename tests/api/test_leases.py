import pytest
from test_lifecycle_contract import code, create, finish, serving

from hostbox.store.store import Store

LEASES = "/v1/machines/t/activity-leases"


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def client(store):
    with serving(store) as client:
        yield client


def fill(client, count, start=0):
    for n in range(start, start + count):
        held = client.put(f"{LEASES}/l{n}", json={"ttlSeconds": 30})
        assert held.status_code == 200, held.text


def test_hold_answers_the_lease_and_counts_as_activity(client):
    before = create(client)
    held = client.put(f"{LEASES}/job.1_a-b", json={"ttlSeconds": 300})
    assert held.status_code == 200
    assert set(held.json()) == {"leaseId", "expiresAt"}
    assert held.json()["leaseId"] == "job.1_a-b"
    assert held.json()["expiresAt"].endswith("Z")
    after = client.get("/v1/machines/t").json()
    assert after["revision"] > before["revision"]
    assert after["lastActivityAt"] >= before["lastActivityAt"]


def test_the_same_call_renews(client):
    create(client)
    first = client.put(f"{LEASES}/a", json={"ttlSeconds": 30}).json()
    second = client.put(f"{LEASES}/a", json={"ttlSeconds": 3600}).json()
    assert second["expiresAt"] > first["expiresAt"]


@pytest.mark.parametrize("ttl", [29, 3601])
def test_ttl_out_of_range_is_refused(client, ttl):
    create(client)
    refused = client.put(f"{LEASES}/a", json={"ttlSeconds": ttl})
    assert code(refused) == (400, "bad_request")
    assert "ttlSeconds" in refused.text


@pytest.mark.parametrize("lease", ["a" * 65, "a%20b", "a!"])
def test_a_bad_lease_id_is_refused(client, lease):
    create(client)
    assert code(client.put(f"{LEASES}/{lease}")) == (400, "bad_request")


def test_a_machine_has_at_most_128_leases_and_can_still_renew(client):
    create(client)
    fill(client, 128)
    refused = client.put(f"{LEASES}/one-more")
    assert code(refused) == (429, "quota_exceeded")
    assert refused.json()["error"]["retryable"] is False
    assert client.put(f"{LEASES}/l0").status_code == 200


def test_a_released_lease_frees_its_place_and_a_second_release_is_fine(client):
    create(client)
    fill(client, 128)
    assert client.delete(f"{LEASES}/l0").status_code == 204
    assert client.delete(f"{LEASES}/l0").status_code == 204
    assert client.put(f"{LEASES}/new").status_code == 200


def test_no_such_machine_is_not_found(client):
    assert code(client.put(f"{LEASES}/a")) == (404, "not_found")
    assert code(client.delete(f"{LEASES}/a")) == (404, "not_found")


@pytest.mark.parametrize("verb", ["stop", "suspend"])
def test_an_explicit_stop_removes_every_lease(client, store, verb):
    create(client)
    fill(client, 3)
    finish(client, client.post(f"/v1/machines/t/{verb}"))
    with store.transaction() as tx:
        assert tx.lease_ends() == {}


def test_a_delete_removes_every_lease(client, store):
    create(client)
    fill(client, 2)
    deleted = client.delete("/v1/machines/t", headers={"X-Confirm-Delete": "t"})
    assert deleted.status_code == 202
    with store.transaction() as tx:
        assert tx.lease_ends() == {}


def test_a_lease_on_a_stopped_machine_says_to_start_it(client):
    create(client)
    finish(client, client.post("/v1/machines/t/stop"))
    refused = client.put(f"{LEASES}/a")
    assert code(refused) == (409, "machine_not_running")
    assert "start it" in refused.text
