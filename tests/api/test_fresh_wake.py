"""A wake right after a failed resume starts the machine from its disk, and says
so once: on stderr for the CLI, in `next` for a tool, and nowhere else."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from hostbox.cli import main as cli
from hostbox.client import hosts
from hostbox.client.client import HostboxError
from hostbox.mcp.server import outcome
from hostbox.mcp.tools import offered

LOST = "could not resume its saved memory, so it started fresh from its disk"
ECHO = {"machine": "t", "cmd": "echo hi"}


def stopped(fake, by_failed_resume=True):
    client = fake.client
    client.settle(client.act("t", "suspend" if by_failed_resume else "stop"))
    if by_failed_resume:  # in a later second than it was last ready, as for real
        converger, now = fake.server.app.state.converger, datetime.now
        converger._now = lambda: now(UTC) + timedelta(seconds=2)
        fake.runtime._host.images.clear()
        with pytest.raises(HostboxError, match="resume_failed"):
            client.settle(client.act("t", "resume"))
    assert client.machine("t")["state"] == "stopped"
    return client


def via_cli(monkeypatch, capsys, client, *argv):
    monkeypatch.setattr(hosts, "reach", lambda *_: nullcontext(client))
    monkeypatch.setattr(hosts, "chosen", lambda *_: None)
    capsys.readouterr()
    assert cli.main(["exec", *argv, "t", "echo", "hi"]) == 0
    return capsys.readouterr()


@pytest.mark.parametrize("argv", [[], ["--json"]], ids=["text", "json"])
def test_the_cli_says_on_stderr_alone_that_the_wake_started_fresh(
    fake, monkeypatch, capsys, argv
):
    said = via_cli(monkeypatch, capsys, stopped(fake), *argv)
    lines = said.err.splitlines()
    assert len(lines) == 1 and LOST in lines[0] and "t " in lines[0], said.err
    assert (json.loads(said.out)["stdout"] if argv else said.out) == "hi\n"
    assert via_cli(monkeypatch, capsys, fake.client, *argv).err == ""
    stopped(fake, by_failed_resume=False)
    normal = via_cli(monkeypatch, capsys, fake.client, *argv)
    assert normal.err == "hostbox: t was stopped; started it\n"


@pytest.mark.parametrize("failed", [True, False], ids=["failed resume", "stopped"])
def test_the_exec_tool_says_it_in_next(fake, failed):
    answer = outcome(stopped(fake, failed), offered(), "exec", ECHO)
    result = json.loads(answer["content"][0]["text"])
    assert not answer["isError"] and result["guestOutput"]["stdout"] == "hi\n"
    assert (LOST in result["next"]) if failed else "next" not in result
