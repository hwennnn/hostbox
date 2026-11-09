import logging
from dataclasses import replace

from test_agent_tokens import DENIED, ask, mint, said

from hostbox.client.client import Client
from hostbox.domain import types as t

VALUE = "sk-the-real-value-0123456789"
SECRET = {"value": VALUE, "hosts": ["api.anthropic.com"]}
METADATA = {"name", "delivery", "hosts", "header", "version", "updatedAt"}


def owner(fake):
    return Client(fake.server.url, "hbo_t")._http


def test_a_secret_is_stored_listed_and_removed_and_its_value_never_read(fake):
    http = owner(fake)
    made = http.put("/v1/secrets/KEY", json=SECRET)
    assert made.status_code == 201, made.text
    assert made.json() == made.json() | {"name": "KEY", "version": 1}
    again = http.put("/v1/secrets/KEY", json=SECRET | {"format": "{value}"})
    assert (again.status_code, again.json()["version"]) == (200, 2)
    (row,) = http.get("/v1/secrets").json()["secrets"]
    assert set(row) == METADATA and row["header"] == "Authorization"
    for answer in (made, again, http.get("/v1/secrets")):
        assert VALUE not in answer.text
    with fake.store.transaction() as tx:
        assert tx.secret("KEY").value == VALUE
    assert http.delete("/v1/secrets/KEY").json() == {"deleted": True}
    assert said(http.delete("/v1/secrets/KEY")) == (404, "not_found")
    assert http.get("/v1/secrets").json() == {"secrets": []}


def test_a_value_in_the_guest_is_reserved_and_a_bad_body_says_no_value(fake, caplog):
    http = owner(fake)
    caplog.set_level(logging.DEBUG)
    env = http.put("/v1/secrets/KEY", json=SECRET | {"delivery": "env"})
    assert said(env) == (400, "feature_disabled")
    for body in (
        SECRET | {"hosts": ["*.anthropic.com"]}, SECRET | {"hosts": []},
        SECRET | {"value": f"{VALUE}\r\nX-Other: 1"}, SECRET | {"format": "Bearer"},
        SECRET | {"header": "Bad Header"}, SECRET | {"delivery": VALUE},
    ):  # fmt: skip
        answer = http.put("/v1/secrets/KEY", json=body)
        assert said(answer) == (400, "bad_request"), body
        assert VALUE not in answer.text
    assert said(http.put("/v1/secrets/1KEY", json=SECRET)) == (400, "bad_request")
    assert http.get("/v1/secrets").json() == {"secrets": []}
    assert VALUE not in caplog.text


def test_an_own_token_may_not_name_a_secret(fake):
    owner(fake).put("/v1/secrets/KEY", json=SECRET)
    client = mint(fake, "a")
    named = {"secrets": ["KEY"], "egress": {"mode": "allowlist"}}
    assert said(ask(client, "POST", "/v1/machines", named)) == DENIED
    mine = client.settle(client.create({"name": "mine", "desiredState": "stopped"}))
    assert said(ask(client, "PATCH", f"/v1/machines/{mine['id']}", named)) == DENIED
    assert said(ask(client, "GET", "/v1/secrets")) == DENIED
    assert said(ask(client, "DELETE", "/v1/secrets/KEY")) == DENIED
    every = mint(fake, "b", t.TokenScope.ALL)
    assert said(ask(every, "PUT", "/v1/secrets/KEY", SECRET)) == DENIED
    assert [x["name"] for x in every.secrets()] == ["KEY"]


def test_a_secret_needs_the_allowlist(fake):
    me, path = Client(fake.server.url, "hbo_t"), f"/v1/machines/{fake.machine['id']}"
    for body in (
        {"secrets": ["KEY"]},
        {"secrets": ["KEY"], "egress": {"mode": "none"}},
    ):
        answer = ask(me, "POST", "/v1/machines", body)
        assert said(answer) == (400, "bad_request") and "secrets" in answer.text
        assert said(ask(me, "PATCH", path, body)) == (400, "bad_request")
    with fake.store.transaction() as tx:
        machine = tx.machine(fake.machine["id"])
        chosen = replace(machine, egress_mode=t.EgressMode.ALLOWLIST, secrets=("KEY",))
        tx.write_machine(chosen)
    off = ask(me, "PATCH", path, {"egress": {"mode": "none"}})
    assert said(off) == (400, "bad_request")


def test_a_secret_is_refused_until_it_can_be_delivered(fake):
    me, path = Client(fake.server.url, "hbo_t"), f"/v1/machines/{fake.machine['id']}"
    me._http.put("/v1/secrets/KEY", json=SECRET)
    allowlist = {"egress": {"mode": "allowlist", "hosts": ["api.anthropic.com"]}}
    with fake.store.transaction() as tx:
        machine = tx.machine(fake.machine["id"])
        tx.write_machine(replace(machine, egress_mode=t.EgressMode.ALLOWLIST))
    before = me.machine(fake.machine["id"])
    for method, url in (("POST", "/v1/machines"), ("PATCH", path)):
        body = {"secrets": ["KEY"]} | (allowlist if method == "POST" else {})
        answer = ask(me, method, url, body)
        assert said(answer) == (400, "feature_disabled"), answer.text
        assert "secrets" in answer.text and "later" in answer.text
    assert me.machine(fake.machine["id"]) == before
    assert len(me.machines()) == 1
    made = ask(me, "POST", "/v1/machines", allowlist | {"secrets": []})
    assert made.status_code == 202, made.text
    emptied = ask(me, "PATCH", path, {"secrets": []})
    assert emptied.json()["secrets"] == [], emptied.text


def test_docker_takes_a_secret_since_it_can_deliver_one(fake):
    me, path = Client(fake.server.url, "hbo_t"), f"/v1/machines/{fake.machine['id']}"
    me._http.put("/v1/secrets/KEY", json=SECRET)
    with fake.store.transaction() as tx:
        machine = tx.machine(fake.machine["id"])
        tx.write_machine(replace(machine, egress_mode=t.EgressMode.ALLOWLIST))
    fake.runtime.kind = "docker"
    chosen = ask(me, "PATCH", path, {"secrets": ["KEY"]})
    assert chosen.json()["secrets"] == ["KEY"], chosen.text


def test_a_value_the_proxy_cannot_put_in_a_header_is_refused_when_stored(fake):
    http = owner(fake)
    for body in (
        SECRET | {"value": f"{VALUE}-€"}, SECRET | {"value": f"{VALUE}\x7f"},
        SECRET | {"value": f"{VALUE}\x01"}, SECRET | {"format": "Bearer\x0b{value}"},
        SECRET | {"format": "Bérer {value}"},
    ):  # fmt: skip
        answer = http.put("/v1/secrets/KEY", json=body)
        assert said(answer) == (400, "bad_request"), body
        assert VALUE not in answer.text
    tabbed = http.put("/v1/secrets/KEY", json=SECRET | {"format": "Bearer\t{value}"})
    assert tabbed.status_code == 201, tabbed.text
