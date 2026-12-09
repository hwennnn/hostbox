import json
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from test_agent_tokens import mint
from test_egress_counts import ask
from test_egress_log import made, refused

from hostbox.cli.main import main
from hostbox.client.client import Client, HostboxError
from hostbox.mcp.tools import offered
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.fake import _finished

CURL = "curl -fsS https://github.com"


def curling(rig, machine, ended=None):
    """The guest's curl goes through the real proxy, and fails as curl does on a 403."""
    real = rig.runtime.exec

    async def exec(instance_id, spec):
        if spec.argv[-1] == CURL:
            said = await ask(rig.runtime.proxy, machine["id"], "github.com")
            failed = "cat /data/nope" if said.endswith(b"403 Forbidden") else "true"
            if ended:
                return ended(said.endswith(b"403 Forbidden"))
            spec = replace(spec, argv=["bash", "-lc", "--", failed])
        return await real(instance_id, spec)

    rig.runtime.exec = exec


def run(client, machine, cmd=CURL):
    return client.exec(machine["name"], {"cmd": cmd})


@pytest.fixture
def cli(fake, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOSTBOX_URL", fake.server.url)

    def hostbox(*argv, token="hbo_t"):
        monkeypatch.setenv("HOSTBOX_TOKEN", token)
        code = main(list(argv))
        out, err = capsys.readouterr()
        return code, out, err

    return hostbox


def test_an_agent_told_the_refused_host_names_it_and_the_owners_command(fake):
    agent = mint(fake, "agent")
    a = made(agent, "a", {"mode": "allowlist", "hosts": []})
    curling(fake, a)
    assert run(agent, a)["egressRefused"] == ["github.com:443"]
    said = offered()["exec"].call(agent, {"machine": "a", "cmd": CURL})
    assert said["exitCode"] == 1 and "egressRefused" not in said["guestOutput"]
    assert "github.com:443" in said["next"]
    assert "hostbox set a --allow github.com" in said["next"]


def test_a_success_a_machine_with_no_network_and_a_failed_read_say_nothing(fake):
    a = made(fake.client, "a")
    refused(fake, a, "github.com")  # before the exec began
    assert "egressRefused" not in run(fake.client, a, "true")
    assert "egressRefused" not in run(fake.client, a, "cat /data/nope")
    tool = offered()["exec"].call(fake.client, {"machine": "a", "cmd": "cat /x"})
    assert "next" not in tool
    curling(fake, fake.machine)
    assert "egressRefused" not in run(fake.client, fake.machine)
    curling(fake, a)
    fake.runtime.egress_log = AsyncMock(side_effect=RuntimeUnavailable("gone"))
    result = run(fake.client, a)
    assert result["exitCode"] == 1 and "egressRefused" not in result


def loud(refused):
    return _finished(7, b"out", b"err") if refused else _finished(0, b"out")


@pytest.mark.parametrize("stream", [(), ("--stream",)])
def test_hostbox_exec_names_the_refused_host_on_stderr_alone(fake, cli, stream):
    a = made(fake.client, "a")
    curling(fake, a, loud)
    code, out, err = cli("exec", *stream, "a", "--", CURL)
    assert (code, out) == (7, "out")
    said, hint = err.split("\n", 1)
    assert said == "err" and hint.count("\n") == 1
    assert hint.startswith("hostbox: the egress proxy refused github.com:443 ")
    assert "hostbox set a --allow github.com adds it" in hint
    assert "hostbox egress a lists" in hint and "get_machine_egress" not in hint
    code, out, err = cli("exec", *stream, "a", "--json", "--", CURL)
    assert code == 7 and err == ""
    last = json.loads(out.splitlines()[-1] if stream else out)
    assert last["egressRefused"] == ["github.com:443"]
    assert cli("set", "a", "--allow", "github.com")[0] == 0  # a success says nothing
    assert cli("exec", *stream, "a", "--", CURL) == (0, "out", "")


def test_set_allow_adds_the_host_and_the_next_exec_reaches_it(fake, cli):
    a = made(fake.client, "a")
    curling(fake, a)
    assert run(fake.client, a)["exitCode"] == 1
    code, out, _ = cli("set", "a", "--allow", "github.com")
    assert code == 0 and "pypi.org github.com" in out
    assert fake.client.machine("a")["egress"]["hosts"] == ["pypi.org", "github.com"]
    assert run(fake.client, a)["exitCode"] == 0
    code, out, _ = cli("set", "a", "--disallow", "pypi.org", "--json")
    assert code == 0 and '"github.com"' in out and '"pypi.org"' not in out


def test_set_allow_by_an_own_token_beyond_the_template_is_refused(fake, cli):
    agent = mint(fake, "agent")
    made(agent, "a", {"mode": "allowlist", "hosts": []})
    code, _, err = cli("set", "a", "--allow", "github.com", token=agent.token)
    assert code == 3 and "may not add an egress host: github.com" in err
    with pytest.raises(HostboxError):
        agent.update("a", {"egress": {"mode": "allowlist", "hosts": ["github.com"]}})


def test_hostbox_egress_prints_the_rows(fake, cli):
    a = made(fake.client, "a")
    refused(fake, a, "github.com")
    code, out, _ = cli("egress", "a")
    assert code == 0
    [head, row] = out.splitlines()
    assert head.split() == ["AT", "HOST", "PORT", "RESULT", "OUT", "IN"]
    assert row.split()[1:4] == ["github.com", "443", "refused"]
    code, out, _ = cli("egress", fake.machine["name"])
    assert code == 0 and "none" in out


def test_a_stale_revision_is_refused_and_set_allow_reads_again(fake, cli, monkeypatch):
    a = made(fake.client, "a")
    hosts = {"mode": "allowlist", "hosts": ["pypi.org", "example.org"]}
    with pytest.raises(HostboxError, match="If-Match") as refusal:
        fake.client.update("a", {"egress": hosts}, revision=a["revision"] - 1)
    assert refusal.value.code == "operation_conflict"
    assert fake.client.machine("a")["egress"]["hosts"] == ["pypi.org"]
    real, raced = Client.machine, []

    def machine(client, name):
        read = real(client, name)
        if not raced:  # another owner writes between this read and the PATCH
            raced.append(fake.client.settle(fake.client.update("a", {"egress": hosts})))
        return read

    monkeypatch.setattr(Client, "machine", machine)
    assert cli("set", "a", "--allow", "github.com")[0] == 0
    monkeypatch.undo()
    want = ["pypi.org", "example.org", "github.com"]
    assert fake.client.machine("a")["egress"]["hosts"] == want


def test_the_hint_offers_the_allow_command_only_where_a_list_could_be_why():
    from hostbox.client.refusal import refused_line

    said = refused_line("a", ["github.com:443", "github.com:8443", "1.2.3.4:443"])
    assert "--allow github.com adds it" in said and "--allow 1.2.3.4" not in said
    assert "only hostnames on port 443" in said
    only = refused_line("a", ["example.com:22"])
    assert "--allow" not in only and "only hostnames on port 443" in only
