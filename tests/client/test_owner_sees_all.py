import json
import tomllib
from argparse import Namespace

import httpx
from test_owner import ON, connect, fed

from hostbox.cli import commands
from hostbox.client.client import Client

NO_TOKEN = {"HOSTBOX_TOKEN": ""}


def names(listed):
    assert listed.returncode == 0, listed.stderr
    return [m["name"] for m in json.loads(listed.stdout)["machines"]]


def agent_sees(owner, remote):
    """What this computer's own agent lists, with the token connect saved."""
    saved = (owner.home / ".hostbox/hosts/devbox.toml").read_text()
    return names(remote("ls", "--json", HOSTBOX_TOKEN=tomllib.loads(saved)["token"]))


def test_the_owner_computer_sees_and_removes_every_machine_on_the_host(
    owner, remote, keychain
):
    joined, _ = connect(owner, "--owner")
    assert "every command on this computer but hostbox mcp" in joined.stdout
    helped = " ".join(owner("connect", "--help").stdout.split())
    assert "every command but hostbox mcp acts as the owner" in helped
    made = remote("token", "create", "other", "--all", "--json")
    theirs = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
    assert remote("create", "--name", "theirs", **theirs).returncode == 0
    me = ON | NO_TOKEN
    assert names(owner("ls", "--json", **me)) == ["theirs"]
    assert remote("token", "revoke", "other").returncode == 0
    listed = owner("ls", **me)
    assert "theirs" in listed.stdout and "only" not in listed.stderr, listed.stderr
    got = owner("get", "theirs", **me)
    assert got.returncode == 0 and "running" in got.stdout, got.stderr
    ran = owner("exec", "theirs", "--", "echo", "hi", **me)
    assert ran.returncode == 0 and "hi" in ran.stdout, ran.stderr
    put = fed(owner, "v\n", "secrets", "set", "KEY", "--host", "pypi.org", **NO_TOKEN)
    assert put.returncode == 0, put.stderr
    wide = ("--egress", "allowlist", "--allow", "pypi.org", "--secret", "KEY")
    made = owner("create", "--name", "mine", *wide, **me)
    assert made.returncode == 0, made.stderr
    assert "made as the owner" in made.stderr and "agent" in made.stderr
    plain = owner("create", "--name", "forme", **me)
    assert plain.returncode == 0 and "owner" not in plain.stderr, plain.stderr
    assert agent_sees(owner, remote) == ["forme"]
    gone = owner("rm", "theirs", "--yes", **me)
    assert gone.returncode == 0, gone.stderr
    assert sorted(names(owner("ls", "--json", **me))) == ["forme", "mine"]


def test_an_own_token_says_it_lists_its_own_machines_and_how_to_see_all(remote):
    made = remote("token", "create", "mine", "--json")
    mine = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
    wide = remote("token", "create", "wide", "--all", "--json")
    wide = {"HOSTBOX_TOKEN": json.loads(wide.stdout)["token"]}
    assert remote("create", "--name", "theirs", **wide).returncode == 0
    empty = remote("ls", **mine)
    assert empty.returncode == 0, empty.stderr
    assert "lists only the machines it made" in empty.stdout
    assert "scope all" in empty.stdout and "sudo hostbox ls" in empty.stdout
    assert remote("create", "--name", "own", **mine).returncode == 0
    some = remote("ls", **mine)
    assert some.stdout.splitlines()[1].startswith("own")
    assert "lists only the machines it made" in some.stderr
    shown = remote("ls", "--json", **mine)
    assert json.loads(shown.stdout)["scope"] == "own" and not shown.stderr
    assert names(shown) == ["own"]
    assert json.loads(remote("ls", "--json", **wide).stdout)["scope"] == "all"
    everything = remote("ls")
    assert "only" not in everything.stderr and "theirs" in everything.stdout
    assert json.loads(remote("ls", "--json").stdout)["scope"] is None


def test_a_computer_paired_without_owner_says_to_connect_as_owner(
    owner, remote, keychain
):
    connect(owner)
    empty = owner("ls", **ON | NO_TOKEN)
    again = "hostbox connect ssh://user@host --name devbox --owner"
    assert again in empty.stdout and "lists only the machines it made" in empty.stdout
    connect(owner, "--owner")
    (handle,) = json.loads(keychain.read_text())
    assert remote("token", "revoke", handle).returncode == 0
    fell = owner("ls", **ON | NO_TOKEN)
    assert fell.returncode == 0, fell.stderr
    assert "revoked or has expired" in fell.stderr and again in fell.stderr
    wide = ("--egress", "allowlist", "--allow", "pypi.org")
    kept = owner("create", "--name", "w", *wide, **ON | NO_TOKEN)
    assert kept.returncode == 3 and "revoked or has expired" in kept.stderr
    assert "scope own" in kept.stderr and again in kept.stderr
    plain = owner("create", "--name", "plain", **ON | NO_TOKEN)
    assert plain.returncode == 0 and "revoked" not in plain.stderr, plain.stderr
    assert agent_sees(owner, remote) == ["plain"]


SPEC = {"vcpus": 1, "memMiB": 512, "persistentDiskGiB": 1}
ROW = {"name": "box", "state": "", "id": "", "template": {"id": "", "version": ""}}
ROW["spec"] = SPEC


def old_ls(capsys, token, rows, json=False):
    def answered(request):
        return httpx.Response(200, json={"machines": rows, "nextCursor": None})

    old = Client("http://127.0.0.1:9", token, transport=httpx.MockTransport(answered))
    commands.ls(old, Namespace(state=None, meta=None, json=json, chosen="devbox"))
    return capsys.readouterr()


def test_a_host_whose_list_has_no_scope_says_to_upgrade_it(capsys):
    said = old_ls(capsys, "hba_x", []).out
    assert said.startswith("No machines.") and "hostbox host upgrade" in said
    some = old_ls(capsys, "hba_x", [ROW])
    assert some.err.count("hostbox host upgrade") == 1 and "box" in some.out
    assert not old_ls(capsys, "hba_x", [ROW], json=True).err
    owner = "hbo_" + "x" * 43
    assert "upgrade" not in str(old_ls(capsys, owner, []))
    assert "upgrade" not in str(old_ls(capsys, owner, [ROW]))


def quiet(done):
    assert done.returncode == 0, done.stderr
    assert "owner" not in done.stderr, done.stderr
    return done


def test_a_maker_goes_as_the_agent_whether_or_not_the_keychain_answers(
    owner, remote, keychain
):
    connect(owner, "--owner")
    me, kept = ON | NO_TOKEN, keychain.read_text()
    quiet(owner("create", "--name", "a", **me))
    assert owner("stop", "a", **me).returncode == 0
    quiet(owner("snapshot", "save", "a", "--name", "s", **me))
    quiet(owner("create", "--name", "b", "--snapshot", "s", **me))
    quiet(owner("fork", "a", "--name", "f", **me))
    assert sorted(agent_sees(owner, remote)) == ["a", "b", "f"]
    nothing = owner("run", "--template", "nope", "--", "true", **me)
    assert nothing.returncode != 0 and "made as the owner" not in nothing.stderr
    ran = owner("run", "--", "true", **me)
    assert ran.returncode == 0 and "made as the owner" not in ran.stderr, ran.stderr
    for gone in ("b", "f"):
        assert owner("rm", gone, "--yes", **me).returncode == 0
    keychain.write_text("{}")
    typo = owner("fork", "nosuch", "--name", "y", **me)
    assert "only what this computer's agent made was searched" in typo.stderr
    quiet(owner("snapshot", "save", "a", "--name", "s2", **me))
    quiet(owner("create", "--name", "c", "--snapshot", "s2", **me))
    quiet(owner("fork", "a", "--name", "g", **me))
    quiet(owner("create", "--name", "d", **me))
    assert sorted(agent_sees(owner, remote)) == ["a", "c", "d", "g"]
    full = owner("create", "--name", "e", **me)
    assert full.returncode != 0 and "machine limit" in full.stderr, full.stderr
    assert "missing here" in full.stderr and "--owner pairs one" in full.stderr
    keychain.write_text(kept)
    made = owner("create", "--name", "e", **me)
    assert made.returncode == 0 and "made as the owner" in made.stderr, made.stderr
    assert sorted(agent_sees(owner, remote)) == ["a", "c", "d", "g"]
    assert "e" in names(owner("ls", "--json", **me))


def test_a_maker_from_what_the_agent_cannot_see_goes_as_the_owner_and_says_so(
    owner, remote, keychain
):
    connect(owner, "--owner")
    made = remote("token", "create", "other", "--all", "--json")
    theirs = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
    assert remote("create", "--name", "theirs", **theirs).returncode == 0
    assert remote("stop", "theirs", **theirs).returncode == 0
    me = ON | NO_TOKEN
    for argv in (
        ("fork", "theirs", "--name", "t"),
        ("snapshot", "save", "theirs", "--name", "os"),
        ("create", "--name", "fromos", "--snapshot", "os"),
    ):
        done = owner(*argv, **me)
        assert done.returncode == 0 and "made as the owner" in done.stderr, done.stderr
    assert agent_sees(owner, remote) == []
    keychain.write_text("{}")
    lost = owner("fork", "theirs", "--name", "t2", **me)
    assert lost.returncode == 4 and "missing here" in lost.stderr, lost.stderr
    assert "t2" not in names(remote("ls", "--json"))


def test_the_hints_follow_the_token_sent_not_the_environment(owner, remote):
    connect(owner)
    again = "hostbox connect ssh://user@host --name devbox --owner"
    odd = ON | {"HOSTBOX_TOKEN": "not-an-agent-token"}
    empty = owner("ls", **odd)
    assert again in empty.stdout and "HOSTBOX_TOKEN" not in empty.stdout
    wide = ("--egress", "allowlist", "--allow", "x.org")
    wide = owner("create", "--name", "w", *wide, **odd)
    assert again in wide.stderr and "HOSTBOX_TOKEN" not in wide.stderr, wide.stderr
