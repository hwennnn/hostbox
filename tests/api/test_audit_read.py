import json
import time
from argparse import Namespace

from test_agent_tokens import DENIED, mint, said
from test_audit import LATER, trail

from hostbox.cli import audit
from hostbox.client.client import Client
from hostbox.domain import types as t
from hostbox.mcp import tools
from hostbox.store.store import Transaction

DAY = 86400


def owner(rig) -> Client:
    return Client(rig.server.url, "hbo_t")


def names(entries) -> list[tuple]:
    return [(e["tokenName"], e["call"], e["status"]) for e in entries]


def test_hostbox_audit_lists_what_a_token_did_in_order(fake, capsys):
    agent = mint(fake, "ci")
    made = agent.settle(agent.create({"name": "a1"}), 60)
    agent.exec("a1", {"cmd": "echo hi > /tmp/x"})
    agent.delete("a1", "a1")
    audit.show(owner(fake), Namespace(token="ci", since=DAY, until=None, json=False))
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[1:5] for line in lines[1:]] == [
        ["ci", "POST", "/v1/machines", made["id"]],
        ["ci", "POST", "/v1/machines/{id}/exec", made["id"]],
        ["ci", "DELETE", "/v1/machines/{id}", made["id"]],
    ]
    assert lines[2].split()[5] == "200" and lines[2].endswith("  echo hi > /tmp/x")
    audit.show(owner(fake), Namespace(token="tok_ci", since=DAY, until=DAY, json=True))
    assert json.loads(capsys.readouterr().out) == {"entries": []}
    audit.show(owner(fake), Namespace(token="tok_ci", since=DAY, until=None, json=True))
    (_, exec, _) = json.loads(capsys.readouterr().out)["entries"]
    assert (exec["machineId"], exec["scope"], exec["code"]) == (made["id"], "own", None)
    assert exec["command"] == "echo hi > /tmp/x" and exec["tokenId"] == "tok_ci"


def test_a_revoked_tokens_trail_is_read_by_its_id_or_its_name(fake):
    agent = mint(fake, "gone")
    agent.settle(agent.create({"name": "g1"}), 60)
    owner(fake).request("DELETE", "/v1/admin/tokens/gone")
    with fake.store.transaction() as tx:  # as retention removes it, 7 days on
        tx._conn.execute("DELETE FROM tokens WHERE id = 'tok_gone'")
    by_name, by_id = owner(fake).audit("gone"), owner(fake).audit("tok_gone")
    assert names(by_name) == names(by_id) == [("gone", "POST /v1/machines", 202)]


def test_scope_all_reads_the_agents_trail_and_no_owner_credentials(fake):
    every = mint(fake, "every", t.TokenScope.ALL, expires=LATER)
    keeper = mint(fake, "keeper", t.TokenScope.OWNER)
    own = mint(fake, "own")
    for client, name in ((own, "o1"), (keeper, "k1"), (own, "o2")):
        client.settle(client.create({"name": name}), 60)
    seen = tools.list_audit(every, {"limit": 1})
    assert names(seen["entries"]) == [("own", "POST /v1/machines", 202)]
    rest = tools.list_audit(every, {"cursor": seen["nextCursor"]})
    assert names(rest["entries"]) == names(seen["entries"]) and not rest["nextCursor"]
    assert [e["tokenName"] for e in owner(fake).audit()] == ["own", "keeper", "own"]
    assert said(own._http.get("/v1/audit")) == DENIED
    assert "list_audit" in tools.for_scope("all", None)
    assert "list_audit" not in tools.for_scope("own", None)


def test_a_read_shows_what_is_held_with_its_seq_and_makes_no_commit(fake, monkeypatch):
    while not (fake.store._keeping and fake.store._keeping.done()):
        time.sleep(0.01)  # the reaper's first tick, which writes what is held
    batches, keep = [], Transaction.keep_audit
    monkeypatch.setattr(Transaction, "keep_audit", lambda *a: batches.append(a) or 0)
    agent, asked = mint(fake, "poll"), {"token": "poll", "limit": 2}
    for n in range(3):
        assert agent._http.get(f"/v1/machines/m{n}").status_code == 404
        page = owner(fake).request("GET", "/v1/audit", params=asked)
    rest = owner(fake).request("GET", "/v1/audit", params=asked | {"cursor": "2"})
    assert batches == [] and len(fake.store._noted) == 3
    seen = [(e["seq"], e["machineId"]) for e in page["entries"] + rest["entries"]]
    assert seen == [(3, "m2"), (2, "m1"), (1, "m0")] and page["nextCursor"] == "2"
    monkeypatch.setattr(Transaction, "keep_audit", keep)
    assert [(e["seq"], e["machine_id"]) for e in trail(fake)] == seen[::-1]
