import json
from datetime import UTC, datetime, timedelta

from test_agent_tokens import mint

from hostbox.domain import types as t

LATER = datetime.now(UTC) + timedelta(days=30)


def trail(rig) -> list[dict]:
    """Every entry, oldest first, once what hostboxd holds is written."""
    with rig.store.records() as tx:
        tx.keep_audit([*rig.store._noted], datetime.now(UTC))
        rig.store._noted.clear()
        rows = tx._conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
    return [dict(row) for row in rows]


def calls(entries) -> list[tuple]:
    return [(e["token_name"], e["call"], e["status"], e["code"]) for e in entries]


def test_what_a_token_did_is_kept_in_order(fake):
    agent = mint(fake, "ci")
    made = agent.settle(agent.create({"name": "a1"}), 60)
    agent.exec("a1", {"cmd": "echo hi > /tmp/x"})
    agent.machine("a1")  # a read that succeeded: no entry
    agent.delete("a1", "a1")
    entries = trail(fake)
    assert [(e["call"], e["machine_id"], e["status"]) for e in entries] == [
        ("POST /v1/machines", made["id"], 202),
        ("POST /v1/machines/{id}/exec", made["id"], 200),
        ("DELETE /v1/machines/{id}", made["id"], 202),
    ]
    assert entries[1]["command"] == "echo hi > /tmp/x" and entries[0]["command"] is None
    assert {(e["token_id"], e["scope"]) for e in entries} == {("tok_ci", "own")}


def test_a_refusal_is_an_entry_with_its_code(fake):
    one = mint(fake, "one", t.TokenScope.MACHINE, fake.machine["id"])
    own = mint(fake, "own")
    assert one.request("GET", f"/v1/machines/{fake.machine['id']}")
    for client, method, path, body in (
        (one, "POST", "/v1/machines", {"name": "x"}),
        (own, "GET", "/v1/machines/t", None),
        (own, "POST", "/v1/machines", {"name": "t"}),
        (own, "POST", "/v1/nowhere", None),
    ):
        headers = {"Idempotency-Key": path}
        assert client._http.request(method, path, json=body, headers=headers).is_error
    entries = trail(fake)
    assert calls(entries) == [
        ("one", "POST /v1/machines", 403, "permission_denied"),
        ("own", "GET /v1/machines/{id}", 404, "not_found"),
        ("own", "POST /v1/machines", 409, "name_taken"),
        ("own", "POST ?", 404, "not_found"),
    ]
    assert entries[1]["machine_id"] == "t"


def test_no_secret_value_and_no_env_reaches_the_trail(fake, tmp_path):
    keeper = mint(fake, "keeper", t.TokenScope.OWNER)
    secret = {"value": "s3cr3t-value-in-a-body", "hosts": ["api.example.com"]}
    assert keeper.request("PUT", "/v1/secrets/KEY", body=secret)
    agent = mint(fake, "env", t.TokenScope.ALL, expires=LATER)
    body = {"cmd": "true", "envs": {"PASS": "an-env-value-kept-nowhere"}}
    assert agent.exec("t", body)["exitCode"] == 0
    entries = trail(fake)
    assert calls(entries) == [
        ("keeper", "PUT /v1/secrets/{name}", 201, None),
        ("env", "POST /v1/machines/{id}/exec", 200, None),
    ]
    assert "s3cr3t" not in json.dumps(entries)
    files = [p for p in tmp_path.iterdir() if p.is_file()]  # the database and WAL
    assert files and not any(b"an-env-value" in p.read_bytes() for p in files)


def test_a_replayed_create_names_the_machine_it_made(fake):
    agent = mint(fake, "retry")
    for _ in range(2):
        said = agent._http.post(
            "/v1/machines", json={"name": "r1"}, headers={"Idempotency-Key": "once"}
        )
        assert said.status_code == 202
    made = said.json()["machineId"]
    entries = trail(fake)
    assert [(e["call"], e["machine_id"]) for e in entries] == 2 * [
        ("POST /v1/machines", made)
    ]


def test_what_an_entry_keeps_from_the_request_is_bounded(fake):
    agent = mint(fake, "long")
    assert agent._http.get("/v1/machines/" + "😀" * 2000).status_code == 404
    assert agent._http.request("X" * 1000, "/v1/machines").is_error
    entries = trail(fake)
    assert entries[0]["machine_id"] == "😀" * 63  # no machine's name is longer
    assert entries[1]["call"] == "X" * 16 + " /v1/machines"
