import re
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest
from test_start_on_boot import settled

from hostbox.cli.commands import describe
from hostbox.client.client import HostboxError
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.lifecycle import SAYS
from hostbox.engine import converger
from hostbox.mcp.server import outcome
from hostbox.mcp.tools import TOOLS
from hostbox.runtime.base import RuntimeUnavailable


def said(fake, machine):
    """The machine object, and the MCP tool's answer, which is the same object."""
    error = machine["lastError"]
    assert error["at"] and error["message"] != error["code"]
    assert error["code"] not in error["message"]
    assert "disk was kept" in error["message"]
    answer = outcome(fake.client, {t.name: t for t in TOOLS}, "get_machine",
                     {"machine": machine["name"]})  # fmt: skip
    assert not answer["isError"]
    assert f'"lastError": {{"code": "{error["code"]}"' in answer["content"][0]["text"]
    assert error["message"] in answer["content"][0]["text"]
    return error


def lines(machine):
    shown = describe(machine)
    assert ": ".join([machine["lastError"]["code"]] * 2) not in shown
    return dict(line.split(":", 1) for line in shown.splitlines())


def row(fake, machine):
    """The machine's rows on the dashboard, as text."""
    url = fake.server.url
    with httpx.Client(base_url=url) as web:
        signed = web.post("/v1/session", json={"token": "hbo_t"},
                          headers={"Origin": url})  # fmt: skip
        assert signed.status_code == 204, signed.text
        page = web.get("/").text
    ours = page.split(f'data-machine="{machine["id"]}"')[1]
    ours = re.split(r"<tr data-machine=|</tbody>", ours)[0]
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", ours)).replace("&#x27;", "'")


def test_a_restart_lost_with_the_host_says_so_and_when_and_that_it_runs(fake):
    client, id = fake.client, fake.machine["id"]
    client.update(id, {"startOnBoot": True})
    fake.runtime.lose_every_instance()
    client.reap()
    again = settled(client, id)
    assert again["state"] == "running"
    error = said(fake, again)
    assert "every running machine on this host stopped" in error["message"].lower()
    shown = lines(again)
    assert error["message"] in shown["last error"]
    assert error["at"][:10] in shown["last error"]
    assert "started again" in shown["since then"]
    assert "running now" in shown["since then"]
    seen = row(fake, again)
    assert error["message"] in seen and "started again" in seen
    assert "hostbox rm" not in seen and "hostbox start" not in seen


def test_a_guest_gone_alone_says_the_host_stayed_up(fake):
    client, id = fake.client, fake.machine["id"]
    client.settle(client.create({"name": "other"}), 60)
    fake.runtime.die(fake.machine["runtime"]["instanceId"])
    client.reap()
    rested = settled(client, id)
    lost = (rested["state"], rested["lastError"]["code"])
    assert lost == ("stopped", "instance_lost")
    assert "host kept running" in said(fake, rested)["message"]
    assert "since then" not in lines(rested)
    seen = row(fake, rested)
    assert rested["lastError"]["message"] in seen and "hostbox start t" in seen
    assert "started again" not in seen


def test_out_of_memory_says_so_and_a_later_start_reads_as_past(fake):
    client, id = fake.client, fake.machine["id"]
    fake.runtime.die(fake.machine["runtime"]["instanceId"], "oom")
    client.reap()
    rested = settled(client, id)
    assert (rested["state"], rested["lastError"]["code"]) == ("stopped", "oom_killed")
    assert "ran out of memory" in said(fake, rested)["message"]
    assert "since then" not in lines(rested)
    assert "ran out of memory" in row(fake, rested)
    again = client.settle(client.act(id, "start"), 60)
    assert again["state"] == "running"
    assert again["lastError"] == rested["lastError"]
    said(fake, again)
    assert "running now" in lines(again)["since then"]
    seen = row(fake, again)
    assert "ran out of memory" in seen and "started again" in seen


def test_a_start_that_gave_up_says_what_was_kept_and_the_cause(fake, monkeypatch):
    client, id = fake.client, fake.machine["id"]
    client.settle(client.act(id, "stop"), 60)
    monkeypatch.setattr(converger, "ATTEMPT_SECONDS", 0)

    async def refuse(*_, **__):
        raise RuntimeUnavailable("the engine is gone")

    monkeypatch.setattr(fake.runtime, "ensure_instance", refuse)
    with pytest.raises(HostboxError, match="the engine is gone"):
        client.settle(client.act(id, "start"), 60)
    rested = client.machine(id)
    assert (rested["state"], rested["lastError"]["code"]) == ("stopped", "start_failed")
    message = said(fake, rested)["message"]
    assert message.startswith(SAYS[Why.START_FAILED])
    assert "the engine is gone" in message


def test_a_row_saved_with_no_message_or_time_reads_in_words(fake):
    id = fake.machine["id"]
    for at in (datetime.now(UTC), None):
        with fake.store.transaction() as tx:
            tx.write_machine(replace(
                tx.machine(id), last_error_code=Why.INSTANCE_LOST,
                last_error_message=None, last_error_at=at,
            ))  # fmt: skip
        machine = fake.client.machine(id)
        assert machine["lastError"]["message"] == SAYS[Why.INSTANCE_LOST]
        shown = lines(machine)
        assert SAYS[Why.INSTANCE_LOST] in shown["last error"]
        assert (f"{at:%Y-%m-%d} " if at else ": ") not in shown["last error"][:7]
        assert "running now" in shown["since then"]
        assert SAYS[Why.INSTANCE_LOST] in row(fake, machine)
