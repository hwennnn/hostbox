"""Retention of `tokens`, as ops.md#retention-of-tokens states it."""

import hashlib
from contextlib import closing
from dataclasses import replace
from datetime import timedelta

import pytest
from test_events_retention import ended_ok
from test_reaper import ended, rows, serving
from test_store import NOW, machine, operation
from test_store_history import steps

from hostbox.domain import types as t
from hostbox.engine import reaper
from hostbox.store import store as kept
from hostbox.store.store import Store, _encode

DAY = timedelta(days=1)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def ids(store):
    return {id for (id,) in rows(store, "SELECT id FROM tokens")}


def mint(client, name, **body):
    made = client.post("/v1/admin/tokens", json={"name": name, **body})
    assert made.status_code == 201, made.text
    return made.json()


def as_(value):
    return {"Authorization": f"Bearer {value}"}


def dated(store, id, **at):
    """The API stamps tokens with real time; the reaper's clock is ahead only while
    the test trims, so a tick of its own loop never sees a token not yet dated."""
    sets = ", ".join(f"{column} = ?" for column in at)
    with store.transaction():
        args = [*(_encode(v) for v in at.values()), id]
        store._conn.execute(f"UPDATE tokens SET {sets} WHERE id = ?", args)


def revoke(client, token):
    done = client.request("DELETE", f"/v1/admin/tokens/{token['id']}", json={})
    assert done.status_code == 200, done.text


def made_with(client, value, name):
    body = {"name": name, "idleAction": "none"}
    made = client.post("/v1/machines", json=body, headers=as_(value))
    assert made.status_code == 202, made.text
    done = ended(client, made.json()["id"])
    assert done["state"] == "succeeded", done
    return done["machine"]["id"]


def trimmed(client, day):
    client.clock.by = timedelta(days=day)
    client.portal.call(client.app.state.reaper.purge)
    while client.portal.call(client.app.state.reaper.trim):
        pass


def test_a_harness_minting_a_token_a_run_for_months_keeps_a_bounded_table(
    store, monkeypatch
):
    monkeypatch.setattr(reaper, "TICK_SECONDS", 0.005)  # its own loop races ours
    with serving(store) as client:
        start = client.clock()
        maker = mint(client, "maker", scope="owner", expiresInDays=365)
        keeper = mint(client, "keeper", maxMachines=1)
        kept_machine = made_with(client, keeper["token"], "kept")
        revoke(client, keeper)
        dated(store, keeper["id"], revoked=start)
        late = mint(client, "late")
        doomed = made_with(client, late["token"], "doomed")
        revoke(client, late)
        dated(store, late["id"], revoked=start)
        first = None
        for day in range(1, 121):
            now = client.clock() + timedelta(days=day)
            run = mint(client, f"run-{day}", maxMachines=1, expiresInDays=1)
            first = first or run
            gone = client.delete(
                f"/v1/machines/{made_with(client, run['token'], f'r{day}')}",
                headers=as_(run["token"]) | {"X-Confirm-Delete": f"r{day}"},
            )
            ended_ok(client, gone)
            if day % 2:
                revoke(client, run)
                dated(store, run["id"], created=now, revoked=now)
            else:
                dated(store, run["id"], created=now, expires=now + DAY)
            if day == 6:
                deleted = client.delete(
                    f"/v1/machines/{doomed}", headers={"X-Confirm-Delete": "doomed"}
                )
                ended_ok(client, deleted)
                with store.transaction():
                    sql = "UPDATE machines SET updated_at = ? WHERE id = ?"
                    store._conn.execute(sql, (_encode(now), doomed))
            trimmed(client, day)
            assert len(ids(store)) <= 9 + 2, day
            assert {maker["id"], keeper["id"]} <= ids(store)
            if day == 8:
                assert late["id"] not in ids(store)
                tombs = client.get("/v1/machines", params={"state": "deleted"})
                tomb = [m for m in tombs.json()["machines"] if m["id"] == doomed]
                assert [m["tokenId"] for m in tomb] == [late["id"]]
            client.clock.by = timedelta()

        assert first["id"] not in ids(store)
        assert client.get(f"/v1/machines/{kept_machine}").json()["tokenId"] == (
            keeper["id"]
        )
        listed = client.get("/v1/admin/tokens", params={"madeBy": maker["id"]})
        assert listed.status_code == 200, listed.text
        removed = client.get("/v1/host", headers=as_(first["token"]))
        unknown = client.get("/v1/host", headers=as_("hba_" + "x" * 43))
        assert removed.status_code == unknown.status_code == 401
        assert removed.json()["error"]["code"] == unknown.json()["error"]["code"]
        said = removed.json()["error"]["message"]
        assert said == unknown.json()["error"]["message"]


def token(id, revoked=None, **changes):
    made = t.Token(
        id=id, name=id, scope=t.TokenScope.OWN, machine_id=None, max_machines=4,
        sha256=hashlib.sha256(id.encode()).hexdigest(), created=NOW - 60 * DAY,
        expires=None, last_used=None, revoked=revoked,
    )  # fmt: skip
    return replace(made, **changes)


def test_a_token_goes_only_once_nothing_kept_names_it(store):
    long_ago, lately = NOW - 30 * DAY, NOW - 6 * DAY
    with store.transaction() as tx:
        for id in ("tok_gone", "tok_machine", "tok_snap", "tok_op", "tok_tomb"):
            tx.insert_token(token(id, long_ago))
        tx.insert_token(token("tok_expired", expires=long_ago))
        tx.insert_token(token("tok_lately", lately))
        tx.insert_token(token("tok_live"))
        tx.insert_token(token("tok_maker", long_ago, scope=t.TokenScope.OWNER))
        tx.insert_token(token("tok_child", long_ago, made_by="tok_maker"))
        tx.insert_token(token("tok_parent", long_ago, scope=t.TokenScope.OWNER))
        tx.insert_token(token("tok_kid", lately, made_by="tok_parent"))
        tx.insert_machine(replace(machine("m_live"), token_id="tok_machine"))
        dead = replace(machine("m_dead"), token_id="tok_tomb", state="deleted")
        tx.insert_machine(dead)
        tx.insert_operation(operation("op_1", machine_id="m_dead", token_id="tok_op"))
        tx._conn.execute(
            """INSERT INTO snapshots VALUES ('sn_1', 'snap', 'm_dead', 'base', '1',
               1, 0, 'ready', ?, 'tok_snap')""",
            (_encode(long_ago),),
        )
    with store.transaction() as tx:
        assert tx.trim_tokens(NOW) == 4
    assert ids(store) == {
        "tok_machine", "tok_snap", "tok_op", "tok_lately", "tok_live",
        "tok_maker", "tok_parent", "tok_kid",
    }  # fmt: skip
    with store.transaction() as tx:
        assert tx.trim_tokens(NOW) == 1
    assert "tok_maker" not in ids(store)
    with store.transaction() as tx:
        assert tx.trim_tokens(NOW) == 0


def test_one_commit_removes_one_batch(store, monkeypatch):
    monkeypatch.setattr(kept, "TOKENS_BATCH", 3)
    with store.transaction() as tx:
        for n in range(7):
            tx.insert_token(token(f"tok_{n}", NOW - 30 * DAY))
    for went in (3, 3, 1, 0):
        with store.transaction() as tx:
            assert tx.trim_tokens(NOW) == went


def dead_tokens(path, count) -> Store:
    store = Store(path)
    old = _encode(NOW - 30 * DAY)
    with store.transaction():
        store._conn.executemany(
            """INSERT INTO tokens (id, name, scope, max_machines, sha256, created,
               revoked) VALUES (?1, ?1, 'own', 4, ?2, ?3, ?3)""",
            (
                (f"tok_{n:06}", hashlib.sha256(b"%d" % n).hexdigest(), old)
                for n in range(count)
            ),
        )
    with store.transaction() as tx:
        tx.insert_token(token("tok_caller"))
    return store


def test_authentication_costs_the_same_against_100000_dead_tokens(tmp_path):
    digest = hashlib.sha256(b"tok_caller").hexdigest()

    def check(store):
        def call():
            with store.transaction() as tx:
                found = tx.token_by_hash(digest)
                assert tx.token_live(found.id, NOW)

        return steps(store, call)

    with closing(dead_tokens(tmp_path / "few", 10)) as few:
        small = check(few)
    with closing(dead_tokens(tmp_path / "many", 100_000)) as many:
        big = check(many)
    assert big <= small + 5, (small, big)


def test_a_database_made_before_the_index_gets_it_when_opened(tmp_path):
    with closing(Store(tmp_path / "db")) as before:
        before._conn.execute("DROP INDEX tokens_made_by")
    with closing(Store(tmp_path / "db")) as after:
        sql = "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?"
        assert ("tokens_made_by",) in [tuple(r) for r in rows(after, sql, "tokens")]
