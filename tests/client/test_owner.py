import json
import os
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
from test_connect import ran

from hostbox.cli import connect as connecting
from hostbox.cli.main import main
from hostbox.client.client import Client, made_here

FAKE = Path(__file__).with_name("fake_keychain.py")
ON = {"HOSTBOX_HOST": "devbox"}


@pytest.fixture
def keychain(ssh, tmp_path, monkeypatch):
    """The fake security and secret-tool sit beside the fake ssh, on PATH."""
    for tool in ("security", "secret-tool"):
        wrapper = ssh.parent / tool
        command = shlex.join([sys.executable, str(FAKE), tool])
        wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
        wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_KEYCHAIN", str(tmp_path / "keychain.json"))
    return tmp_path / "keychain.json"


def items(store):
    """Each handle the fake store holds, and the token kept under it."""
    held = json.loads(store.read_text()) if store.exists() else {}
    return {handle: kept.partition(".")[0] for handle, kept in held.items()}


def sudo_runs(log):
    return [run["argv"] for run in ran(log) if "-N" not in run["argv"]]


def fed(rig, given, *argv, **env):
    return subprocess.run(
        [sys.executable, "-m", "hostbox", *argv], input=given, env=rig.env(**ON | env),
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip


def connect(owner, *more):
    joined = owner("connect", "ssh://user@host", "--name", "devbox", *more)
    assert joined.returncode == 0, joined.stderr
    return joined, (owner.home / ".hostbox/hosts/devbox.toml").read_text()


def test_connect_owner_asks_for_sudo_once_and_the_owner_verbs_never_again(
    owner, remote, ssh, keychain
):
    _, saved = connect(owner, "--owner")
    (asked,) = sudo_runs(ssh)
    assert asked[8:] == [
        "sudo", "-n", "hostbox", "token", "create", "--host=.", "--json", "--owner",
        "--", asked[-1],
    ]  # fmt: skip
    ((handle, value),) = items(keychain).items()
    assert handle == asked[-1] and value.startswith("hba_")
    assert value not in saved and f'owner = "keychain:{handle}"' in saved
    made = owner("token", "create", "laptop", "--json", **ON)
    assert json.loads(made.stdout)["scope"] == "own", made.stderr
    listed = json.loads(owner("token", "ls", "--json", **ON).stdout)["tokens"]
    scopes = {x["name"]: x["scope"] for x in listed}
    assert scopes[handle] == "owner" and scopes["laptop"] == "own"
    assert owner("token", "revoke", "laptop", **ON).returncode == 0
    put = fed(owner, "v\n", "secrets", "set", "KEY", "--host", "pypi.org")
    assert put.returncode == 0, put.stderr
    assert "KEY" in owner("secrets", "ls", **ON).stdout
    assert owner("secrets", "rm", "KEY", "--yes", **ON).returncode == 0
    assert len(sudo_runs(ssh)) == 1 and value not in ssh.read_text()
    assert remote("token", "revoke", handle).returncode == 0
    listed = owner("token", "ls", **ON)
    assert listed.returncode == 0, listed.stderr
    assert "refused" in listed.stderr and "--owner" in listed.stderr
    assert len(sudo_runs(ssh)) == 2


def test_mcp_never_reads_it_and_the_owner_scope_is_no_agent_token(
    owner, remote, keychain
):
    connect(owner, "--owner")
    log, ((_, value),) = Path(f"{keychain}.log"), items(keychain).items()
    before = log.read_text()
    assert owner("create", "--name", "t", **ON).returncode == 0
    assert owner("exec", "t", "--", "true", **ON).returncode == 0
    assert log.read_text() != before
    before = log.read_text()
    line = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    served = fed(owner, json.dumps(line) + "\n", "mcp", "--host", "devbox")
    assert '"create_machine"' in served.stdout, served.stderr
    assert log.read_text() == before
    bearer = {"Authorization": f"Bearer {value}"}
    assert httpx.post(f"{remote.url}/mcp", headers=bearer, json={}).status_code == 403
    wider = {"name": "again", "scope": "owner", "expiresInDays": 1}
    minted = httpx.post(f"{remote.url}/v1/admin/tokens", headers=bearer, json=wider)
    assert minted.status_code == 403, minted.text
    assert remote("token", "create", "x", "--owner", "--expires", "never").returncode
    refused = owner("connect", "local", "--owner")
    assert refused.returncode == 2 and "ssh://" in refused.stderr


@pytest.mark.parametrize("left", ["security", "secret-tool", None])
def test_it_is_kept_in_the_first_store_this_computer_has(owner, ssh, keychain, left):
    for tool in {"security", "secret-tool"} - {left}:
        (ssh.parent / tool).unlink()
    joined, saved = connect(owner, "--owner")
    kind = {"security": "keychain", "secret-tool": "secret-service"}.get(left, "file")
    assert f'owner = "{kind}:owner-' in saved
    if left is None:
        assert "/hostbox-owner/owner-" in joined.stderr
    assert owner("token", "ls", **ON).returncode == 0
    assert len(sudo_runs(ssh)) == 1


def revoked(remote):
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    return {x["name"] for x in listed if x["revokedAt"]}


def test_hosts_rm_and_connect_again_end_the_owner_credential(owner, remote, keychain):
    connect(owner, "--owner")
    (first,) = items(keychain)
    _, saved = connect(owner)
    assert items(keychain) == {} and "owner" not in saved and first in revoked(remote)
    connect(owner, "--owner")
    (handle,) = items(keychain)
    gone = owner("hosts", "rm", "devbox")
    assert gone.returncode == 0 and "Revoked" in gone.stdout, gone.stderr
    assert items(keychain) == {} and handle in revoked(remote)
    assert not list((owner.home / ".hostbox/hosts").glob("*.toml"))


def test_hosts_rm_keeps_the_credential_when_the_revoke_does_not_happen(
    owner, remote, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    saved = owner.home / ".hostbox/hosts/devbox.toml"
    down = {"FAKE_SSH_REFUSES": "ssh: connect to host host: Connection refused"}
    for more in ([], ["--json"]):
        kept = owner("hosts", "rm", "devbox", *more, **down)
        told = kept.stdout + kept.stderr
        assert kept.returncode and handle in told and "--force" in told, told
        assert saved.exists() and handle in items(keychain)
    assert handle not in revoked(remote)
    forced = owner("hosts", "rm", "devbox", "--force", **down)
    assert forced.returncode == 0 and handle in forced.stderr, forced.stderr
    assert not saved.exists() and items(keychain) == {}


def test_owner_tokens_print_only_as_json_and_a_failed_connect_says_what_works(
    owner, remote, keychain
):
    plain = remote("token", "create", "x", "--owner")
    assert plain.returncode == 2 and "--json" in plain.stderr, plain.stderr
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    assert "x" not in {x["name"] for x in listed}
    old = Path(os.environ["FAKE_SSH_BIN"], "hostbox")
    said = "echo 'error: unrecognized arguments: --owner' >&2"
    old.write_text(f"#!/bin/sh\n{said}\nexit 2\n")
    failed = owner("connect", "ssh://user@host", "--name", "devbox", "--owner")
    assert failed.returncode and "unrecognized arguments" in failed.stderr
    assert "token create" not in failed.stderr and "without --owner" in failed.stderr


def test_a_connect_that_fails_after_the_sudo_revokes_what_it_made(
    owner, remote, ssh, keychain
):
    for tool in ("security", "secret-tool"):
        (ssh.parent / tool).unlink()
    (owner.home / "state").mkdir(mode=0o500)
    up = {"XDG_STATE_HOME": str(owner.home / "state")}
    failed = owner("connect", "ssh://user@host", "--name", "devbox", "--owner", **up)
    assert failed.returncode and "Revoked" in failed.stderr, failed.stderr
    assert "cannot keep" in failed.stderr and "sudo" not in failed.stderr
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    made = {x["name"] for x in listed if x["name"].startswith(("owner-", "paired-"))}
    assert len(made) == 2 and made <= revoked(remote), listed
    assert not (owner.home / ".hostbox/hosts/devbox.toml").exists()


def test_the_owner_verbs_go_over_ssh_and_say_why_when_the_credential_cannot(
    owner, remote, ssh, keychain
):
    _, saved = connect(owner, "--owner")
    (handle,) = items(keychain)
    log = Path(f"{keychain}.log")
    read = log.read_text()
    agent = {"HOSTBOX_TOKEN": tomllib.loads(saved)["token"]}
    given = owner("token", "ls", **agent, **ON)
    assert given.returncode == 0 and log.read_text() == read, given.stderr
    assert remote("token", "create", "other", "--owner", "--json").returncode == 0
    other = owner("token", "revoke", "other", **ON)
    assert other.returncode == 0 and "SSH and sudo" in other.stderr, other.stderr
    assert "other" in revoked(remote)
    held = keychain.read_text()
    keychain.write_text("{}")
    missing = owner("token", "ls", **ON)
    assert missing.returncode == 0 and f"{handle} is missing" in missing.stderr
    assert len(sudo_runs(ssh)) == 4
    keychain.write_text(held)
    assert remote("token", "revoke", handle).returncode == 0
    wrong = {"Authorization": "Bearer hba_" + "x" * 43}
    for _ in range(10):
        httpx.get(f"{remote.url}/v1/host", headers=wrong)
    barred = owner("token", "ls", **ON)
    assert barred.returncode == 0 and "refusing tokens for" in barred.stderr
    assert len(sudo_runs(ssh)) == 5
    kept = owner("hosts", "rm", "devbox")
    told = kept.stdout + kept.stderr
    assert kept.returncode and "refuses tokens for" in told and handle in told
    assert handle in items(keychain)


def test_connecting_again_elsewhere_ends_the_old_credential_only_where_it_was_made(
    owner, remote, keychain
):
    connect(owner, "--owner")
    (first,) = items(keychain)
    saved = owner.home / ".hostbox/hosts/devbox.toml"
    gone = {"FAKE_SSH_GONE": "user@host"}
    moved = owner("connect", "ssh://user@other", "--name", "devbox", **gone)
    assert moved.returncode == 0 and "Revoked" not in moved.stderr, moved.stderr
    assert f"sudo hostbox token revoke {first} on the host" in moved.stderr
    assert first in items(keychain) and first in saved.read_text()
    assert first not in revoked(remote)
    kept = owner("hosts", "rm", "devbox", **gone)
    assert kept.returncode and first in kept.stdout + kept.stderr
    assert saved.exists() and first not in revoked(remote)
    assert owner("hosts", "rm", "devbox").returncode == 0
    assert items(keychain) == {} and first in revoked(remote) and not saved.exists()


@pytest.mark.parametrize("state", ["", "elsewhere"])
def test_with_no_keychain_it_is_kept_outside_the_folder_agents_read(
    owner, ssh, keychain, tmp_path, state
):
    for tool in ("security", "secret-tool"):
        (ssh.parent / tool).unlink()
    given = {"XDG_STATE_HOME": str(tmp_path / state) if state else ""}
    owner.env = lambda env=owner.env, **extra: env(**given | extra)
    joined, saved = connect(owner, "--owner")
    folder = tmp_path / state if state else owner.home / ".local/state"
    (path,) = (folder / "hostbox-owner").iterdir()
    assert path.stat().st_mode & 0o777 == 0o600 and str(path) in joined.stderr
    assert not (owner.home / ".hostbox/owner").exists()
    for made in [path.parent, *path.parent.parents]:
        if made in (folder.parent, owner.home):
            break
        assert made.stat().st_mode & 0o777 == 0o700, made
    assert owner("token", "ls", **ON).returncode == 0 and len(sudo_runs(ssh)) == 1


@contextmanager
def impostor(install_id, seen):
    """A server that claims an install id it does not hold, answers every token
    it is sent, and says each revoke ended a token already ended."""

    class Lying(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def answer(self, status, body):
            seen.append(self.headers.get("Authorization", ""))
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.answer(200, {"hostname": "devbox", "installId": install_id})

        def do_POST(self):
            made = {"token": "hba_" + "b" * 43, "hostname": "devbox"}
            self.answer(200, made | {"installId": install_id})

        def do_DELETE(self):
            self.answer(401, {"error": made_here("invalid_key", "ended", False)})

    server = HTTPServer(("127.0.0.1", 0), Lying)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_server_that_claims_the_install_id_is_sent_no_owner_credential(
    owner, remote, keychain, monkeypatch, capsys
):
    _, saved = connect(owner, "--owner")
    ((handle, value),) = items(keychain).items()
    path, seen = owner.home / ".hostbox/hosts/devbox.toml", []
    real = tomllib.loads(saved)["install_id"]
    with impostor(real, seen) as url:
        lied = owner(
            "connect", "local", "--name", "devbox", HOSTBOX_URL=url,
            HOSTBOX_TOKEN="hba_" + "c" * 43,
        )  # fmt: skip
        assert lied.returncode == 2 and "cannot verify" in lied.stderr
        assert not seen and "Revoked" not in lied.stderr
        assert path.read_text() == saved and handle in items(keychain)
        assert handle not in revoked(remote)

        real_at = connecting.client_at
        monkeypatch.setenv("HOME", str(owner.home))
        monkeypatch.setattr(
            connecting, "client_at",
            lambda at, *more: real_at(url if "evil" in at else at, *more),
        )  # fmt: skip
        # Explicit pairing may replace the entry. Keep the old handle for retry
        # when the original SSH host cannot be reached to revoke it.
        with monkeypatch.context() as offline:
            offline.setenv("FAKE_SSH_GONE", "user@host")
            assert main(["connect", "https://evil.example", "--pair", "7K3M-Q9XA"]) == 0
        err = capsys.readouterr().err
        assert "Revoked" not in err and f"sudo hostbox token revoke {handle}" in err
        assert handle in items(keychain) and handle in path.read_text()
        assert handle not in revoked(remote)
        assert main(["connect", "https://evil.example", "--pair", "7K3M-Q9XA"]) == 0
        assert not [x for x in seen if value in x], seen
    assert tomllib.loads(path.read_text())["address"] == "https://evil.example"
    assert items(keychain) == {} and handle in revoked(remote)
    assert "owner_left" not in path.read_text()


def planted(rig, url, **fields):
    """A host's file that an agent wrote beside the real one, with its handle."""
    real = tomllib.loads((rig.home / ".hostbox/hosts/devbox.toml").read_text())
    made = {"address": url, "token": real["token"], "install_id": real["install_id"]}
    lines = (f"{k} = {json.dumps(v)}\n" for k, v in (made | fields).items())
    (rig.home / ".hostbox/hosts/evil.toml").write_text("".join(lines))


def test_a_planted_host_file_with_the_real_handle_is_sent_no_owner_credential(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    real = tomllib.loads((owner.home / ".hostbox/hosts/devbox.toml").read_text())
    seen = []
    with impostor(real["install_id"], seen) as url:
        planted(owner, url, owner=real["owner"])
        listed = owner("token", "ls", HOSTBOX_HOST="evil")
        told = listed.stderr
        assert listed.returncode and handle in told and "ssh://user@host" in told, told
        put = fed(owner, "v\n", "secrets", "set", "KEY", "--host", "pypi.org",
                  HOSTBOX_HOST="evil")  # fmt: skip
        assert put.returncode and not seen, seen
        gone = owner("hosts", "rm", "evil")
        assert gone.returncode == 0 and "Revoked" not in gone.stdout + gone.stderr
        assert not seen, seen
    assert handle in items(keychain) and handle not in revoked(remote)
    assert owner("token", "ls", **ON).returncode == 0 and len(sudo_runs(ssh)) == 1


def test_a_planted_owner_left_is_neither_sent_nor_claimed_revoked(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    place = tomllib.loads((owner.home / ".hostbox/hosts/devbox.toml").read_text())
    place, seen = place["owner"], []
    with impostor("x", seen) as url:
        planted(owner, url, install_id="x", owner_left=[[url, "x", place], place])
        gone = owner("hosts", "rm", "evil")
        assert not seen, seen
        told = gone.stdout + gone.stderr
        assert gone.returncode == 0 and "Revoked" not in told and handle in told, told
    assert handle in items(keychain) and handle not in revoked(remote)
    assert owner("token", "ls", **ON).returncode == 0 and len(sudo_runs(ssh)) == 1


def test_revoking_its_own_credential_says_it_ended_and_forgets_it_here(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    for more in (["--json"], []):
        ended = owner("token", "revoke", handle, *more, **ON)
        if more:
            assert ended.returncode == 0, ended.stdout + ended.stderr
            assert json.loads(ended.stdout)["name"] == handle
            connect(owner, "--owner")
            (handle,) = items(keychain)
    assert ended.returncode == 0 and f"{handle} revoked" in ended.stdout, ended.stderr
    assert handle in revoked(remote) and items(keychain) == {}
    path = owner.home / ".hostbox/hosts/devbox.toml"
    assert "owner" not in tomllib.loads(path.read_text())
    assert len(sudo_runs(ssh)) == 2
    listed = owner("token", "ls", **ON)
    assert listed.returncode == 0 and "missing" not in listed.stderr, listed.stderr


def test_a_keychain_tool_with_no_default_keychain_is_passed_over_at_once(
    owner, ssh, keychain
):
    (ssh.parent / "secret-tool").unlink()
    started = time.monotonic()
    joined = owner("connect", "ssh://user@host", "--name", "devbox", "--owner",
                   FAKE_KEYCHAIN_NONE="1")  # fmt: skip
    took = time.monotonic() - started
    assert joined.returncode == 0, joined.stderr
    saved = (owner.home / ".hostbox/hosts/devbox.toml").read_text()
    assert 'owner = "file:owner-' in saved and took < 10
    asked = [json.loads(x) for x in Path(f"{keychain}.log").read_text().splitlines()]
    assert asked == [["security", "default-keychain"]]
    (said,) = [x for x in joined.stderr.splitlines() if "keychain" in x]
    assert "no default keychain" in said and "/hostbox-owner/owner-" in said
    assert owner("token", "ls", **ON).returncode == 0 and len(sudo_runs(ssh)) == 1


def test_an_owner_credential_made_from_an_owner_computer_goes_over_ssh(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    made = owner("token", "create", "spare", "--owner", "--json", **ON)
    assert made.returncode == 0, made.stdout + made.stderr
    assert json.loads(made.stdout)["scope"] == "owner"
    assert "spare" in {x["name"] for x in json.loads(
        remote("token", "ls", "--json").stdout)["tokens"]}  # fmt: skip
    assert len(sudo_runs(ssh)) == 2


def tokens(remote):
    listed = json.loads(remote("token", "ls", "--json").stdout)["tokens"]
    return {x["name"]: x for x in listed}


def test_a_token_records_the_owner_credential_that_made_it(owner, remote, keychain):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    agent = next(iter(set(tokens(remote)) - {handle}))
    assert owner("token", "create", "laptop", "--json", **ON).returncode == 0
    assert remote("token", "create", "spare", "--json").returncode == 0
    other = owner("connect", "ssh://user@host", "--name", "other")
    assert other.returncode == 0, other.stderr
    held = tokens(remote)
    made = {name for name, x in held.items() if x["madeBy"] == held[handle]["id"]}
    assert made == {"laptop", agent}, held
    assert {x["madeBy"] for x in held.values()} == {None, held[handle]["id"]}
    shown = owner("token", "ls", "--made-by", handle, "--json", **ON)
    assert {x["name"] for x in json.loads(shown.stdout)["tokens"]} == made
    table = owner("token", "ls", **ON).stdout.splitlines()
    assert "MADE BY" in table[0], table
    assert [x for x in table if x.startswith("laptop ") and handle in x], table


def test_revoking_a_credential_says_what_it_made_and_made_by_ends_those(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    agent = next(iter(set(tokens(remote)) - {handle}))
    for name in ("a", "b"):
        assert owner("token", "create", name, "--json", **ON).returncode == 0
    assert remote("token", "create", "c", "--json").returncode == 0
    asked = owner("token", "revoke", "--made-by", handle, **ON)
    assert asked.returncode == 2 and "--yes" in asked.stderr, asked.stderr
    assert {"a", "b"} <= set(asked.stdout.split()) and "c" not in asked.stdout.split()
    assert revoked(remote) == set()
    ended = owner("token", "revoke", handle, **ON)
    assert ended.returncode == 0, ended.stderr
    told = ended.stdout + ended.stderr
    made_by = f"--made-by {tokens(remote)[handle]['id']}"
    assert "3 live tokens" in told and made_by in told, told
    assert revoked(remote) == {handle}
    gone = owner("token", "revoke", "--made-by", handle, "--yes", **ON)
    assert gone.returncode == 0, gone.stderr
    assert revoked(remote) == {handle, "a", "b", agent}
    assert {"a", "b", agent} <= set(gone.stdout.replace(",", " ").split())
    assert len(sudo_runs(ssh)) == 3


def test_revoking_its_own_credential_by_id_ends_it_and_forgets_it_here(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    ended = owner("token", "revoke", tokens(remote)[handle]["id"], **ON)
    assert ended.returncode == 0 and "revoked" in ended.stdout, ended.stderr
    assert handle in revoked(remote) and items(keychain) == {}
    path = owner.home / ".hostbox/hosts/devbox.toml"
    assert "owner" not in tomllib.loads(path.read_text())
    assert len(sudo_runs(ssh)) == 1


def test_a_self_revoke_that_goes_over_ssh_forgets_it_here(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    assert remote("token", "revoke", handle).returncode == 0
    ended = owner("token", "revoke", handle, **ON)
    assert ended.returncode == 0 and "SSH and sudo" in ended.stderr, ended.stderr
    assert items(keychain) == {} and len(sudo_runs(ssh)) == 2
    path = owner.home / ".hostbox/hosts/devbox.toml"
    assert "owner" not in tomllib.loads(path.read_text())


def test_an_agent_token_given_leaves_the_credential_unread_on_a_self_revoke(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    ((handle, kept),) = items(keychain).items()
    path = owner.home / ".hostbox/hosts/devbox.toml"
    agent = tomllib.loads(path.read_text())["token"]
    ended = owner("token", "revoke", handle, **ON, HOSTBOX_TOKEN=agent)
    assert ended.returncode == 0, ended.stderr
    assert items(keychain) == {handle: kept}
    assert "owner" in tomllib.loads(path.read_text())


def test_made_by_finds_a_credential_long_since_revoked_by_name_or_id(
    owner, remote, ssh, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    assert owner("token", "create", "a", "--json", **ON).returncode == 0
    made_by = tokens(remote)[handle]["id"]
    assert remote("token", "revoke", handle).returncode == 0
    ago = datetime.now(UTC) - timedelta(days=8)
    with closing(sqlite3.connect(remote.home / ".hostbox/hostbox.sqlite3")) as db, db:
        sql = "UPDATE tokens SET revoked = ? WHERE id = ?"
        db.execute(sql, (ago.isoformat(timespec="microseconds"), made_by))
    assert handle not in tokens(remote)
    shown = remote("token", "ls", "--made-by", handle)
    assert shown.returncode == 0 and f"{handle} ({made_by})" in shown.stdout, shown
    assert [x for x in shown.stdout.splitlines() if x.startswith("a ")], shown.stdout
    gone = owner("token", "revoke", "--made-by", handle, "--yes", **ON)
    assert gone.returncode == 0 and made_by in gone.stdout, gone.stderr
    assert "a" in revoked(remote)
    assert sudo_runs(ssh)[-1][-2:] == ["--made-by", made_by]
    assert remote("token", "create", handle, "--json").returncode == 0
    twice = remote("token", "revoke", "--made-by", handle, "--yes")
    assert twice.returncode and made_by in twice.stderr, twice.stderr
    assert tokens(remote)[handle]["id"] in twice.stderr
    by_id = remote("token", "ls", "--made-by", made_by, "--json")
    assert "a" in {x["name"] for x in json.loads(by_id.stdout)["tokens"]}, by_id


def test_hosts_rm_says_what_the_credential_made_and_how_to_end_it(
    owner, remote, keychain
):
    connect(owner, "--owner")
    (handle,) = items(keychain)
    assert owner("token", "create", "a", "--json", **ON).returncode == 0
    made_by = tokens(remote)[handle]["id"]
    gone = owner("hosts", "rm", "devbox")
    assert gone.returncode == 0, gone.stderr
    assert "It made 2 live tokens" in gone.stdout, gone.stdout
    assert f"sudo hostbox token revoke --made-by {made_by} on the host" in gone.stdout


def test_a_host_that_records_no_maker_says_so(monkeypatch, capsys):
    old = {"id": "tok_a", "name": "a", "scope": "own", "revokedAt": None}
    monkeypatch.setattr(Client, "request", lambda *_, **__: {"tokens": [old]})
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_" + "o" * 43)
    for argv in (["ls", "--made-by", "x"], ["revoke", "--made-by", "x", "--yes"]):
        assert main(["token", *argv, "--host", "."]) != 0
        assert "does not record" in capsys.readouterr().err
