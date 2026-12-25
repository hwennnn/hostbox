import json
import socket
import sys
import tomllib
from argparse import Namespace
from pathlib import Path

import pytest
from cli_rig import Rig
from test_connect import ran
from test_mac_install import RUNNING
from test_owner import fed, items, revoked
from test_owner_sees_all import NO_TOKEN, names

from hostbox.cli import acting, connect
from hostbox.cli import mac as on_mac
from hostbox.cli.parser import build
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import save
from hostbox.client.keychain import Kept, opened
from hostbox.host import mac as on_host
from hostbox.host.box import strict

FAKE = Path(__file__).with_name("fake_limactl.py")
LOCAL = {"HOSTBOX_HOST": "local", "HOSTBOX_URL": ""} | NO_TOKEN
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINEzHJXQwN9RnNgZVWw/lUjFv6ugA0lXEIiVteelTb1b"
NEW = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOZ0BHm8jiNb7c6k8Ae1Z1DzSjx8m7dYXvLFk3Qd2Hc5"


@pytest.fixture
def mac(owner, remote, ssh, keychain, monkeypatch):
    """The Mac's client, whose virtual machine is the rig's host: the fake
    limactl runs each command it is given there, as root."""
    shim = ssh.parent / "limactl"
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE} "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("HOME", str(owner.home))
    monkeypatch.delenv("LIMA_HOME", raising=False)
    monkeypatch.setenv("FAKE_LIMA_KEY", KEY)
    owner.keychain = keychain
    return owner


def install_id(remote):
    owner = (remote.home / ".hostbox/token").read_text()
    return Client(remote.url, owner).host()["installId"]


def installed(remote):
    on_mac.saver(remote.url)(install_id(remote), strict)


def local(mac):
    return tomllib.loads((mac.home / ".hostbox/hosts/local.toml").read_text())


def opened_with(mac):
    """The host key the owner credential's item is sealed with."""
    ((sealed),) = json.loads(mac.keychain.read_text()).values()
    return opened(sealed).address.partition("#")[2]


def owners(remote):
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    return [x["name"] for x in listed if x["name"].startswith("owner-")]


def theirs(remote):
    made = remote("token", "create", "other", "--all", "--json")
    other = {"HOSTBOX_TOKEN": json.loads(made.stdout)["token"]}
    assert remote("create", "--name", "theirs", **other).returncode == 0
    assert remote("token", "revoke", "other").returncode == 0


def test_a_mac_install_pairs_its_owner_and_the_mac_acts_on_every_machine(
    mac, remote, ssh, keychain
):
    installed(remote)
    ((handle, value),) = items(keychain).items()
    saved = local(mac)
    assert (saved["owner"], saved["lima"]) == (f"keychain:{handle}", "hostbox")
    assert value not in str(saved) and saved["token"].startswith("hba_")
    theirs(remote)
    vm = (ssh.parent / "lima.log").read_text()
    assert names(mac("ls", "--json", **LOCAL)) == ["theirs"]
    got = mac("get", "theirs", **LOCAL)
    assert got.returncode == 0 and "running" in got.stdout, got.stderr
    ran = mac("exec", "theirs", "--", "echo", "hi", **LOCAL)
    assert ran.returncode == 0 and "hi" in ran.stdout, ran.stderr
    put = fed(mac, "v\n", "secrets", "set", "KEY", "--host", "pypi.org", **LOCAL)
    assert put.returncode == 0, put.stderr
    wide = ("--egress", "allowlist", "--allow", "pypi.org", "--secret", "KEY")
    made = mac("create", "--name", "wide", *wide, **LOCAL)
    assert made.returncode == 0 and "made as the owner" in made.stderr, made.stderr
    plain = mac("create", "--name", "forme", **LOCAL)
    assert plain.returncode == 0 and "owner" not in plain.stderr, plain.stderr
    agent = {"HOSTBOX_TOKEN": saved["token"]}
    assert names(remote("ls", "--json", **agent)) == ["forme"]
    log = Path(f"{keychain}.log").read_text()
    line = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    served = fed(mac, json.dumps(line) + "\n", "mcp", "--host", "local", **NO_TOKEN)
    assert '"create_machine"' in served.stdout, served.stderr
    assert Path(f"{keychain}.log").read_text() == log
    assert mac("rm", "theirs", "--yes", **LOCAL).returncode == 0
    assert sorted(names(mac("ls", "--json", **LOCAL))) == ["forme", "wide"]
    assert (ssh.parent / "lima.log").read_text() == vm


def test_an_install_from_before_gains_it_on_connect_local_and_keeps_its_agent(
    mac, remote, ssh
):
    old = json.loads(remote("token", "create", "paired-old", "--json").stdout)
    save("local", remote.url, old["token"], install_id(remote), lima="hostbox")
    theirs(remote)
    hint = mac("ls", **LOCAL)
    assert "hostbox connect local --name local lists every machine" in hint.stdout
    assert "limactl" not in hint.stdout and "sudo" not in hint.stdout
    joined = mac("connect", "local", **LOCAL)
    assert joined.returncode == 0 and "As its owner" in joined.stdout, joined.stderr
    assert local(mac)["token"] == old["token"] and "owner" in local(mac)
    assert names(mac("ls", "--json", **LOCAL)) == ["theirs"]
    # The key it pinned is made to last, as an install does, and it has one name.
    lines = (ssh.parent / "lima.log").read_text().splitlines()
    shelled = [json.loads(x) for x in lines]
    assert [x[-1] for x in shelled if x[-3:-1] == ["sh", "-c"]] == [on_host.KEEP_KEYS]
    save("local", remote.url, old["token"], "an-older-install", lima="hostbox")
    again = mac("connect", "local", **LOCAL)
    assert again.returncode == 0 and "Connected to local," in again.stdout, again.stderr
    hosts = (mac.home / ".hostbox/hosts").glob("*.toml")
    assert [x.name for x in hosts] == ["local.toml"]


def test_another_installs_credential_is_refused_and_rm_and_purge_end_it(
    mac, remote, keychain
):
    installed(remote)
    held = json.loads(keychain.read_text())
    ((handle, sealed),) = held.items()
    other = Kept(opened(sealed).token, remote.url, "another-install").sealed()
    keychain.write_text(json.dumps({handle: other}))
    refused = mac("ls", **LOCAL)
    assert refused.returncode == 2 and "by another install" in refused.stderr
    keychain.write_text(json.dumps(held))
    gone = mac("hosts", "rm", "local")
    assert gone.returncode == 0 and "Revoked the owner credential" in gone.stdout
    assert items(keychain) == {} and handle in revoked(remote)
    installed(remote)
    assert len(items(keychain)) == 1
    listed = json.dumps(RUNNING) + "\n"
    purge = build().parse_args(["host", "uninstall", "--purge", "--confirm", "hostbox"])
    run = lambda argv: listed if argv[:2] == ("limactl", "list") else ""  # noqa: E731
    assert on_mac.uninstall(None, purge, run=run) == 0
    assert items(keychain) == {}


def test_a_rerun_keeps_a_live_owner_credential_when_only_the_agent_died(mac, remote):
    installed(remote)
    held, agent = items(mac.keychain), local(mac)["token"]
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    (paired,) = [x["name"] for x in listed if x["name"].startswith("paired-")]
    assert remote("token", "revoke", paired).returncode == 0
    installed(remote)
    assert items(mac.keychain) == held and local(mac)["token"] != agent
    assert not set(held) & revoked(remote)


def test_connect_local_keeps_both_and_names_no_token_to_revoke(mac, remote):
    installed(remote)
    held, agent = items(mac.keychain), local(mac)["token"]
    joined = mac("connect", "local", **LOCAL)
    assert joined.returncode == 0 and "As its owner" in joined.stdout, joined.stderr
    assert "--made-by" not in joined.stdout + joined.stderr
    assert items(mac.keychain) == held and local(mac)["token"] == agent
    ((handle, _),) = held.items()
    assert remote("token", "revoke", handle).returncode == 0
    again = mac("connect", "local", **LOCAL)
    assert again.returncode == 0 and "As its owner" in again.stdout, again.stderr
    assert "--made-by" not in again.stdout + again.stderr
    assert handle not in items(mac.keychain) and local(mac)["token"] == agent
    Client(remote.url, agent).host()


def test_connect_local_knows_the_mac_by_its_vm_after_hosts_rm(mac, remote):
    installed(remote)
    assert mac("hosts", "rm", "local").returncode == 0
    here = NO_TOKEN | {"HOSTBOX_URL": remote.url}
    joined = mac("connect", "local", **here)
    assert joined.returncode == 0 and "As its owner" in joined.stdout, joined.stderr
    assert local(mac)["lima"] == "hostbox" and len(items(mac.keychain)) == 1
    theirs(remote)
    assert names(mac("ls", "--json", **LOCAL)) == ["theirs"]


def test_connect_local_says_what_stops_the_vm_pairing(mac, remote, monkeypatch):
    here = NO_TOKEN | {"HOSTBOX_URL": remote.url}
    monkeypatch.setenv("FAKE_LIMA_STATUS", "Stopped")
    stopped = mac("connect", "local", **here)
    assert stopped.returncode != 0 and "hostbox up starts" in stopped.stderr
    monkeypatch.delenv("FAKE_LIMA_STATUS")
    monkeypatch.setenv("FAKE_LIMA_OLD", "1")
    old = mac("connect", "local", **here)
    assert old.returncode != 0 and "hostbox up" not in old.stderr, old.stderr
    assert "unrecognized arguments: --owner" in old.stderr
    assert "hostbox host install --from" in old.stderr


def test_a_failed_pairing_that_kept_the_agent_revokes_only_what_it_made(
    remote, keychain, capsys
):
    def run(*words):
        done = remote(*words[2:])
        return done.returncode, done.stdout, done.stderr

    agent = json.loads(remote("token", "create", "mine", "--json").stdout)["token"]
    args = Namespace(machine=None)
    with pytest.raises(HostboxError):
        with connect.as_owner(args, remote.url, run, connect.MAC, agent):
            raise HostboxError(made_here("internal", "saving failed", False))
    said = capsys.readouterr().err
    assert "Revoked owner-" in said and "paired-" not in said, said
    Client(remote.url, agent).host()


def test_the_owner_credential_goes_only_through_the_vms_own_ssh(
    mac, remote, ssh, monkeypatch
):
    installed(remote)
    ((_, value),) = items(mac.keychain).items()
    theirs(remote)
    with socket.create_server(("127.0.0.1", 0)) as squat:
        port = squat.getsockname()[1]
        save("local", **local(mac) | {"address": f"http://127.0.0.1:{port}"})
        assert names(mac("ls", "--json", **LOCAL)) == ["theirs"]
        (*_, opened) = [x for x in ran(ssh.parent / "ssh.log") if "-N" in x["argv"]]
        pinned = ("StrictHostKeyChecking=yes", "NoHostAuthenticationForLocalhost=no")
        assert set(pinned) <= set(opened["argv"]) and "lima-hostbox" in opened["argv"]
        assert str(mac.home / ".lima/hostbox/ssh.config") in opened["argv"]
        assert opened["known"] == f"lima-hostbox {KEY}\n"
        # A squatter on Lima's SSH port while the virtual machine is down.
        monkeypatch.setenv("FAKE_LIMA_STATUS", "Stopped")
        monkeypatch.setenv("FAKE_SSH_HOST_KEY", NEW)
        vm = (ssh.parent / "lima.log").read_text()
        down = mac("ls", **LOCAL)
        assert down.returncode != 0 and "hostbox up" in down.stderr, down.stderr
        assert value not in down.stderr and opened_with(mac) == KEY
        read = (ssh.parent / "lima.log").read_text().removeprefix(vm)
        assert read and "cat" not in read  # Listed, and no key read from it.
        squat.setblocking(False)
        with pytest.raises(BlockingIOError):  # No one ever connected to it.
            squat.accept()


def test_a_restart_that_gave_the_vm_new_host_keys_reseals_the_pin_once(
    mac, remote, ssh, monkeypatch
):
    installed(remote)
    held = items(mac.keychain)
    theirs(remote)
    monkeypatch.setenv("FAKE_LIMA_KEY", NEW)
    listed = mac("ls", "--json", **LOCAL)
    assert listed.returncode == 0 and names(listed) == ["theirs"], listed.stderr
    assert items(mac.keychain) == held and opened_with(mac) == NEW
    assert len(owners(remote)) == 1 and revoked(remote) == {"other"}
    tunnels = [x["known"] for x in ran(ssh.parent / "ssh.log") if "-N" in x["argv"]]
    assert tunnels[-2:] == [f"lima-hostbox {KEY}\n", f"lima-hostbox {NEW}\n"]
    assert mac("ls", **LOCAL).returncode == 0
    tunnels = [x["known"] for x in ran(ssh.parent / "ssh.log") if "-N" in x["argv"]]
    assert tunnels[-2:] == [f"lima-hostbox {NEW}\n"] * 2
    gone = mac("hosts", "rm", "local")
    assert gone.returncode == 0 and "Revoked the owner credential" in gone.stdout
    assert items(mac.keychain) == {} and set(held) <= revoked(remote)


def test_a_key_another_shows_while_the_vm_runs_never_says_hostbox_up(
    mac, remote, monkeypatch
):
    installed(remote)
    ((_, value),) = items(mac.keychain).items()
    monkeypatch.setenv("FAKE_SSH_HOST_KEY", NEW)
    refused = mac("ls", **LOCAL)
    assert refused.returncode != 0 and "Host key verification" in refused.stderr
    assert "hostbox up" not in refused.stderr and value not in refused.stderr
    assert opened_with(mac) == KEY


def test_a_mac_is_saved_once_as_local(mac, remote):
    installed(remote)
    held, saved = items(mac.keychain), local(mac)
    other = mac("connect", "local", "--name", "work", **LOCAL)
    assert other.returncode != 0 and "saved once, as local" in other.stderr
    assert not (mac.home / ".hostbox/hosts/work.toml").exists()
    assert items(mac.keychain) == held and local(mac) == saved


def test_connect_local_refuses_an_address_that_reaches_another_install(
    mac, remote, tmp_path_factory
):
    installed(remote)
    assert mac("hosts", "rm", "local").returncode == 0
    live = live_tokens(remote)
    dev = Rig(tmp_path_factory.mktemp("dev")).up()
    try:
        joined = mac("connect", "local", **NO_TOKEN | {"HOSTBOX_URL": dev.url})
    finally:
        dev.stop()
    assert joined.returncode != 0, joined.stdout
    assert "cannot verify" in joined.stderr and dev.url not in joined.stderr
    assert not (mac.home / ".hostbox/hosts/local.toml").exists()
    assert items(mac.keychain) == {} and live_tokens(remote) == live


def live_tokens(remote):
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    return {x["name"] for x in listed if not x["revokedAt"]}


def test_the_credential_is_never_sent_on_a_client_that_is_not_the_tunnel(mac, remote):
    """The keychain is read twice, where to go and what to send. A first read
    that fails (an unlock prompt cancelled) leaves the client on the loopback
    address, which proves nothing: the second read must not send there."""
    installed(remote)
    with socket.create_server(("127.0.0.1", 0)) as squat:
        saved = local(mac) | {"address": f"http://127.0.0.1:{squat.getsockname()[1]}"}
        client = Client(saved["address"], saved["token"])
        why, then = acting.credential("local", saved, client)
        assert "not sent" in why and "again" in then, (why, then)
        assert client.token == saved["token"] and client.sent != "owner"
        squat.setblocking(False)
        with pytest.raises(BlockingIOError):
            squat.accept()
