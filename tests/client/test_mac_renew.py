"""A Mac renews its owner credential near its end, or past it, through limactl
shell, and never an ssh:// host's, where that would cost a sudo prompt."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

from test_mac_owner import LOCAL, installed, local, theirs
from test_owner import connect as paired
from test_owner import items, revoked, sudo_runs
from test_owner_sees_all import names

from hostbox.cli import acting, connect


def ends_in(remote, days):
    """Moves the end of each live owner credential, as the clock would."""
    at = datetime.now(UTC) + timedelta(days=days)
    text = at.isoformat(timespec="microseconds").replace("+00:00", "Z")
    sql = "UPDATE tokens SET expires = ? WHERE scope = 'owner' AND revoked IS NULL"
    with closing(sqlite3.connect(remote.home / ".hostbox/hostbox.sqlite3")) as db:
        with db:
            db.execute(sql, (text,))


def live_owners(remote):
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    now = datetime.now(UTC)
    live = [x for x in listed if x["scope"] == "owner" and not x["revokedAt"]]
    return {x["name"]: x["expiresAt"] for x in live
            if datetime.fromisoformat(x["expiresAt"]) > now}  # fmt: skip


def shelled(ssh):
    return (ssh.parent / "lima.log").read_text()


def test_a_credential_near_its_end_is_renewed_by_the_first_owner_command(
    mac, remote, ssh
):
    installed(remote)
    (old,), agent = items(mac.keychain), local(mac)["token"]
    theirs(remote)
    ends_in(remote, acting.RENEW_DAYS - 1)
    listed = mac("ls", "--json", **LOCAL)
    assert listed.returncode == 0 and names(listed) == ["theirs"], listed.stderr
    assert "a new one was made through limactl shell" in listed.stderr
    assert f"Revoked the owner credential {old}" in listed.stderr
    ((new, ends),) = live_owners(remote).items()
    assert new != old and old in revoked(remote) and list(items(mac.keychain)) == [new]
    assert datetime.fromisoformat(ends) > datetime.now(UTC) + timedelta(days=80)
    assert local(mac)["token"] == agent and "owner_left" not in local(mac)
    # Renewed once: the next command runs nothing in the virtual machine.
    vm = shelled(ssh)
    assert names(mac("ls", "--json", **LOCAL)) == ["theirs"] and shelled(ssh) == vm


def test_an_expired_credential_on_a_running_vm_is_renewed_not_the_agents_view(
    mac, remote
):
    installed(remote)
    (old,), agent = items(mac.keychain), local(mac)["token"]
    theirs(remote)
    ends_in(remote, -1)
    listed = mac("ls", "--json", **LOCAL)
    assert listed.returncode == 0 and names(listed) == ["theirs"], listed.stderr
    assert "agent token" not in listed.stderr, listed.stderr
    (new,) = live_owners(remote)
    assert list(items(mac.keychain)) == [new] != [old] and local(mac)["token"] == agent


def test_an_install_renews_a_credential_near_its_end(mac, remote):
    installed(remote)
    (old,), agent = items(mac.keychain), local(mac)["token"]
    ends_in(remote, 3)
    installed(remote)
    (new,) = live_owners(remote)
    assert list(items(mac.keychain)) == [new] != [old] and old in revoked(remote)
    assert local(mac)["token"] == agent


def test_a_stopped_vm_renews_nothing_and_says_hostbox_up(
    mac, remote, ssh, monkeypatch
):
    installed(remote)
    held = items(mac.keychain)
    theirs(remote)
    ends_in(remote, -1)
    monkeypatch.setenv("FAKE_LIMA_STATUS", "Stopped")
    vm = shelled(ssh)
    down = mac("ls", "--json", **LOCAL)
    assert down.returncode == 0 and names(down) == [], down.stderr
    assert "hostbox up" in down.stderr and "agent token" in down.stderr, down.stderr
    assert items(mac.keychain) == held and live_owners(remote) == {}
    assert "shell" not in shelled(ssh).removeprefix(vm)


def test_a_renewal_that_cannot_revoke_the_old_one_records_it(
    mac, remote, monkeypatch
):
    installed(remote)
    (old,), agent = items(mac.keychain), local(mac)["token"]
    ends_in(remote, 3)
    with monkeypatch.context() as patched:
        patched.setattr(connect, "revoked", lambda *_, **__: "the host is gone")
        fresh = connect.renew("local", local(mac))
    (new,) = items(mac.keychain).keys() - {old}
    assert items(mac.keychain)[new] == fresh and local(mac)["token"] == agent
    assert local(mac)["owner"] == f"keychain:{new}"
    assert local(mac)["owner_left"] == [f"keychain:{old}"]
    gone = mac("hosts", "rm", "local")
    assert gone.returncode == 0, gone.stderr
    assert {old, new} <= revoked(remote) and items(mac.keychain) == {}


def test_an_ssh_hosts_credential_near_its_end_is_not_renewed(
    owner, remote, ssh, keychain
):
    paired(owner, "--owner")
    held, log = items(keychain), ssh.parent / "ssh.log"
    ends_in(remote, 1)
    before = sudo_runs(log)
    listed = owner("ls", HOSTBOX_HOST="devbox")
    assert listed.returncode == 0 and "renew" not in listed.stderr, listed.stderr
    assert sudo_runs(log) == before and items(keychain) == held
    assert list(live_owners(remote)) == list(held)


def test_revoking_its_own_credential_near_its_end_ends_it_and_makes_no_other(
    mac, remote
):
    """The owner revokes to stop holding one: a renewal first would defeat it."""
    installed(remote)
    (old,) = items(mac.keychain)
    ends_in(remote, 3)
    gone = mac("token", "revoke", old, **LOCAL)
    assert gone.returncode == 0 and "a new one was made" not in gone.stderr, gone.stderr
    assert live_owners(remote) == {} and old in revoked(remote)
    assert not items(mac.keychain) and "owner" not in local(mac)
