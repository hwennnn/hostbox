import json
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from hostbox.cli import main as cli
from hostbox.client import hosts
from hostbox.client.client import HostboxError
from hostbox.engine.reasons import clean_reason
from hostbox.mcp.server import outcome
from hostbox.mcp.tools import offered
from hostbox.runtime.base import (
    DiskBusy,
    DiskMissing,
    ImageMissing,
    RuntimeUnavailable,
    Unsupported,
)

ENGINE = "uids and gids must be in range 0-2147483647"


def fast_retries(worker):
    at, naps = worker._now(), []

    async def sleep(seconds):
        nonlocal at
        at += timedelta(seconds=seconds)
        naps.append(seconds)

    worker._now, worker._sleep = lambda: at, sleep
    return naps


@pytest.mark.parametrize("reason", [ENGINE, "jailer: Exec format error"])
@pytest.mark.parametrize("action", ["create", "start"])
def test_start_reason_reaches_every_surface(fake, monkeypatch, capsys, caplog,
                                          reason, action):
    client = fake.client
    client.settle(client.act("t", "stop"))
    naps = fast_retries(fake.server.app.state.converger)
    refusal = RuntimeUnavailable(reason, "POST /containers/create: ")
    monkeypatch.setattr(fake.runtime, "ensure_instance", AsyncMock(side_effect=refusal))
    monkeypatch.setattr(hosts, "reach", lambda *_: nullcontext(client))
    monkeypatch.setattr(hosts, "chosen", lambda *_: None)
    argv = ["create", "--name", "c"] if action == "create" else ["start", "t"]
    if action == "create":
        argv += ["--env", "DEBUG=1", "--env", "LANG=C", "--env", "X=a"]
    assert cli.main(argv) == 75
    assert reason in capsys.readouterr().err
    name = "c" if action == "create" else "t"
    operation = client.operations(name)[0]
    assert operation["error"]["message"] == reason
    assert client.machine(name)["lastError"]["message"].endswith(f"Cause: {reason}")
    assert cli.main(["get", name]) == 0
    assert reason in capsys.readouterr().out
    records = [r.getMessage() for r in caplog.records
               if operation["id"] in r.getMessage()]
    assert len(records) == 2 and all(reason in r for r in records)
    assert "POST /containers/create: " in records[0]
    assert sum(naps) >= 120 and len(naps) > 2
    args = {"name": "mcp"} if action == "create" else {"machine": "t"}
    answer = outcome(client, offered(), f"{action}_machine", args)
    assert answer["isError"]
    assert json.loads(answer["content"][0]["text"])["message"] == reason


@pytest.mark.parametrize(("error", "said"), [
    (DiskBusy, "the machine's disk is in use"),
    (DiskMissing, "the machine's disk is missing"),
    (ImageMissing, "the machine's suspended image is missing or cannot be resumed"),
    (Unsupported, "this runtime does not support m_"),
])
def test_a_failure_that_holds_only_an_id_is_put_in_words(
    fake, monkeypatch, capsys, error, said
):
    client = fake.client
    client.settle(client.act("t", "stop"))
    fast_retries(fake.server.app.state.converger)
    refusal = error(client.machine("t")["id"])
    monkeypatch.setattr(fake.runtime, "ensure_instance", AsyncMock(side_effect=refusal))
    monkeypatch.setattr(hosts, "reach", lambda *_: nullcontext(client))
    monkeypatch.setattr(hosts, "chosen", lambda *_: None)
    assert cli.main(["start", "t"]) != 0
    message = client.operations("t")[0]["error"]["message"]
    assert message.startswith(said) and message in capsys.readouterr().err


def test_start_reason_is_bounded_and_scrubbed(fake, monkeypatch, caplog):
    fast_retries(fake.server.app.state.converger)
    secret, env = "private-credential", "private-environment"
    fake.client.request("PUT", "/v1/secrets/key", body={
        "value": secret, "hosts": ["example.com"],
    })
    token = "hba_" + "a" * 43
    reason = f"engine refused\n\x1b\u2028{secret} {env} {token} " + "x" * 400
    monkeypatch.setattr(fake.runtime, "ensure_instance", AsyncMock(
        side_effect=RuntimeUnavailable(reason),
    ))
    made = fake.client.create({"name": "bad", "env": {"CUSTOM": env}})
    with pytest.raises(HostboxError, match="engine refused"):
        fake.client.settle(made)
    said = fake.client.operations("bad")[0]["error"]["message"]
    assert len(said) <= 300 and all(c.isprintable() for c in said)
    assert env in said
    for value in (secret, token):
        assert value not in said + caplog.text
    assert clean_reason("credential-long credential redacted", [
        "credential", "credential-long", "redacted",
    ]) == "[redacted] [redacted] [redacted]"
    said = clean_reason("a cat 1 2147483647", ["a", "1"])
    assert said == "[redacted] cat [redacted] 2147483647"


@pytest.mark.docker
def test_real_engine_start_refusal(docker, monkeypatch, capsys):
    docker.client.settle(docker.client.act("t", "stop"))
    fast_retries(docker.server.app.state.converger)
    monkeypatch.setattr(docker.runtime, "_disk_uid", AsyncMock(return_value=2**31))
    monkeypatch.setattr(hosts, "reach", lambda *_: nullcontext(docker.client))
    monkeypatch.setattr(hosts, "chosen", lambda *_: None)
    assert cli.main(["start", "t"]) == 75
    assert ENGINE in capsys.readouterr().err
    assert ENGINE == docker.client.operations("t")[0]["error"]["message"]
    assert docker.client.machine("t")["lastError"]["message"].endswith(ENGINE)
