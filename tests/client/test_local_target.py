import os
from unittest.mock import Mock

import pytest

from hostbox.cli import connect
from hostbox.cli.parser import build
from hostbox.client import client, hosts
from hostbox.lock import hold

LOCAL = "http://127.0.0.1:8931"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("URL", "TOKEN", "HOST"):
        monkeypatch.delenv(f"HOSTBOX_{key}", raising=False)
    for kind in ("CONFIG", "RUN", "DATA"):
        monkeypatch.setenv(f"HOSTBOX_{kind}_DIR", str(tmp_path))
    monkeypatch.setattr(connect, "the_mac", lambda _: {})
    monkeypatch.setattr(connect, "saved_as", Mock())
    monkeypatch.setattr(client, "stored_token", Mock(return_value="hbo_fixture"))
    monkeypatch.setattr(client.Client, "request", Mock(side_effect=AssertionError))
    fd = hold(tmp_path / "hostboxd.pid")
    (tmp_path / "hostboxd.url").write_text(LOCAL)
    try:
        yield tmp_path
    finally:
        os.close(fd)


@pytest.mark.parametrize("case", ["url", "host", "missing", "bad", "other port"])
def test_pairing_refuses_uncertain_targets_before_credentials(local, case, monkeypatch):
    url = local / "hostboxd.url"
    if case == "missing":
        url.unlink()
    elif case == "bad":
        url.write_text("https://private.example/secret")
    elif case == "host":
        monkeypatch.setenv("HOSTBOX_HOST", "remote")
    else:
        other = "https://user:secret@private.example" if case == "url" else LOCAL + "0"
        monkeypatch.setenv("HOSTBOX_URL", other)
    with pytest.raises(client.HostboxError) as caught:
        connect.joined(build().parse_args(["connect", "local"]))
    said = str(caught.value)
    assert "secret" not in said and "private.example" not in said
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


def test_local_pairing_ignores_saved_default_and_uses_daemon(local, monkeypatch):
    hosts.save("remote", "https://remote.example", "hba_fixture", "id")
    monkeypatch.setenv("HOSTBOX_URL", "http://localhost:8931/")
    seen = []

    def request(self, method, path, *args, **kwargs):
        seen.append((self.url, self.token))
        return {"installId": "test", "token": "hba_new"}

    monkeypatch.setattr(client.Client, "request", request)
    connect.joined(build().parse_args(["connect", "local"]))
    assert seen == [(LOCAL, "hbo_fixture")] * 2
    assert connect.saved_as.call_args.args[2] == LOCAL


def test_remote_never_inherits_local_token(local, monkeypatch):
    monkeypatch.setenv("HOSTBOX_URL", "https://remote.example")
    with pytest.raises(client.HostboxError):
        client.Client.from_env()
    client.stored_token.assert_not_called()
    monkeypatch.setenv("HOSTBOX_TOKEN", "hba_given")
    remote = client.Client.from_env()
    assert (remote.url, remote.token) == ("https://remote.example", "hba_given")
    client.stored_token.assert_not_called()


def test_saved_loopback_at_another_port_keeps_its_agent(local, monkeypatch):
    monkeypatch.setattr(hosts, "stored_token", client.stored_token)
    hosts.save("other", "http://127.0.0.1:8999", "hba_saved", "id", scope="host")
    with hosts.reach("other") as selected:
        assert selected.token == "hba_saved"
    client.stored_token.assert_not_called()


def test_stale_record_does_not_authorize_pairing(local, monkeypatch):
    monkeypatch.setattr(client, "holder", lambda _: None)
    with pytest.raises(client.HostboxError):
        connect.joined(build().parse_args(["connect", "local"]))
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


def test_explicit_here_selects_only_local_state(local, monkeypatch):
    hosts.save("remote", "https://remote.example", "hba_fixture", "id")
    monkeypatch.setenv("HOSTBOX_HOST", "remote")
    with hosts.reach(hosts.chosen(".")) as here:
        assert here.url == LOCAL and here.token == "hbo_fixture"
    monkeypatch.setenv("HOSTBOX_URL", "https://private.example/secret")
    client.stored_token.reset_mock()
    with pytest.raises(client.HostboxError):
        with hosts.reach(hosts.chosen(".")):
            pytest.fail("unexpected client")
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


@pytest.mark.parametrize("case", [
    "group", "closed lock", "stale", "missing", "remote URL", "named host",
    "tampered", "admin",
])  # fmt: skip
def test_installed_pairing_permissions(case, tmp_path, monkeypatch):
    from pathlib import Path

    from hostbox import dirs

    install = dirs.Dirs(tmp_path / "etc", tmp_path / "var", tmp_path / "run")
    monkeypatch.setattr(dirs, "INSTALL", install)
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in (*dirs.NAMES, "HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    install.config.mkdir(mode=0o750)
    install.run.mkdir(mode=0o700)
    token = install.config / "token"
    token.write_text("hbo_synthetic")
    token.chmod(0o640)
    record, lock = install.run / "hostboxd.url", install.run / "hostboxd.pid"
    lock.write_text("123")
    lock.chmod(0o600)
    if case != "missing":
        address = "https://private.example/secret" if case == "tampered" else LOCAL
        record.write_text(address)
        record.chmod(0o600)
    stat = Path.stat

    def permissions(path, **kwargs):
        if case == "group" and path.parent == install.run:
            raise PermissionError("private runtime directory")
        return stat(path, **kwargs)

    def holder(path):
        assert path == lock
        if case == "closed lock":
            raise PermissionError("private pid")
        return None if case == "stale" else 123

    monkeypatch.setattr(Path, "stat", permissions)
    monkeypatch.setattr(client, "holder", holder)
    monkeypatch.setattr(connect, "the_mac", lambda _: {})
    monkeypatch.setattr(connect, "saved_as", Mock())
    read = Mock(wraps=client.stored_token)
    monkeypatch.setattr(client, "stored_token", read)
    request = Mock(return_value={"installId": "fixture", "token": "hba_new"})
    monkeypatch.setattr(client.Client, "request", request)
    if case == "remote URL":
        monkeypatch.setenv("HOSTBOX_URL", "https://user:secret@private.example")
    if case == "named host":
        monkeypatch.setenv("HOSTBOX_HOST", "elsewhere")
    args = build().parse_args(["connect", "local"])
    if case == "admin":
        connect.joined(args)
        assert request.call_count == 2 and read.call_count == 1
        return
    with pytest.raises(client.HostboxError) as caught:
        connect.joined(args)
    said = str(caught.value)
    assert "secret" not in said and "private.example" not in said
    assert "hostbox connect ssh://USER@ADDR" in said
    if case in ("group", "closed lock"):
        with pytest.raises(client.HostboxError) as refused:
            client.Client.from_env()
        assert refused.value.status == 403
    read.assert_not_called()
    request.assert_not_called()


def test_saved_localhost_uses_verified_numeric_address(local, monkeypatch):
    monkeypatch.setattr(hosts, "stored_token", client.stored_token)
    hosts.save("here", "http://localhost:8931/", "hba_saved", "id", scope="host")
    with hosts.reach("here") as selected:
        assert (selected.url, selected.token) == (LOCAL, "hbo_fixture")


def test_new_lock_cannot_authorize_the_previous_daemons_address(local):
    os.utime(local / "hostboxd.url", (1, 1))
    with pytest.raises(client.HostboxError):
        connect.joined(build().parse_args(["connect", "local"]))
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


@pytest.mark.parametrize("case", ["wrong owner", "shared", "symlink", "changed pid"])
def test_untrusted_runtime_state_refuses_before_reading_token(local, monkeypatch, case):
    record = local / "hostboxd.url"
    if case == "wrong owner":
        from pathlib import Path

        original = Path.lstat

        def stat(path):
            return Mock(st_uid=-1) if path == record else original(path)

        monkeypatch.setattr(Path, "lstat", stat)
    elif case == "shared":
        record.chmod(0o666)
    elif case == "symlink":
        record.symlink_to(record.rename(local / "elsewhere"))
    else:
        monkeypatch.setattr(client, "holder", Mock(side_effect=[123, 456]))
    with pytest.raises(client.HostboxError):
        connect.joined(build().parse_args(["connect", "local"]))
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


@pytest.mark.parametrize("port", [8931, 8932])
def test_mac_target_comes_from_the_vm_forward(monkeypatch, tmp_path, port):
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOSTBOX_HOST", "local")
    monkeypatch.setenv("HOSTBOX_URL", f"http://localhost:{port}/")
    vm = {"name": connect.mac.NAME, "status": "Running", "config": {
        "message": connect.mac.MADE,
        "portForwards": [connect.mac.LOOPBACK | {
            "guestPort": connect.mac.PORT, "hostPort": 8931,
        }],
    }}  # fmt: skip
    monkeypatch.setattr(connect.tunnel, "ran", lambda _: (0, json.dumps(vm), ""))
    monkeypatch.setattr(connect, "saved_or_none", lambda _: None)
    monkeypatch.setattr(connect, "on_the_mac", Mock())
    args = build().parse_args(["connect", "local"])
    if port == 8931:
        connect.joined(args)
        assert connect.on_the_mac.call_args.args[1]["address"] == LOCAL
    else:
        with pytest.raises(client.HostboxError):
            connect.joined(args)
        connect.on_the_mac.assert_not_called()


@pytest.mark.parametrize("part", ["CONFIG", "RUN"])
def test_mixed_directories_refused_before_owner_access(local, monkeypatch, part):
    other = local / "other"
    other.mkdir()
    monkeypatch.setenv(f"HOSTBOX_{part}_DIR", str(other))
    if part == "RUN":
        monkeypatch.setattr(client, "holder", lambda _: 123)
        (other / "hostboxd.pid").write_text("123")
        (other / "hostboxd.url").write_text(LOCAL)
    with pytest.raises(client.HostboxError):
        client.Client.from_env(local=True)
    client.stored_token.assert_not_called()


def test_local_selector_cannot_override_saved_remote_alias(local, monkeypatch):
    hosts.save("local", "https://private.example", "hba_fixture", "id")
    monkeypatch.setenv("HOSTBOX_HOST", "local")
    with pytest.raises(client.HostboxError):
        connect.joined(build().parse_args(["connect", "local"]))
    client.stored_token.assert_not_called()
    client.Client.request.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "different", "duplicate", "ignored"])
def test_mac_saved_address_requires_current_forward(tmp_path, monkeypatch, case):
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOSTBOX_HOST", "local")
    monkeypatch.delenv("HOSTBOX_URL", raising=False)
    rule = connect.mac.LOOPBACK | {"guestPort": connect.mac.PORT, "hostPort": 8931}
    rules = {"missing": [], "different": [rule | {"hostPort": 8932}],
             "duplicate": [rule, rule], "ignored": [rule | {"ignore": True}]}
    config = {"message": connect.mac.MADE, "portForwards": rules[case]}
    vm = {"name": connect.mac.NAME, "status": "Running", "config": config}
    hosts.save("local", LOCAL, "hba_fixture", "id", lima=connect.mac.NAME)
    monkeypatch.setattr(connect.tunnel, "ran", lambda _: (0, json.dumps(vm), ""))
    monkeypatch.setattr(connect, "on_the_mac", Mock())
    with pytest.raises(client.HostboxError):
        connect.joined(build().parse_args(["connect", "local"]))
    connect.on_the_mac.assert_not_called()


@pytest.mark.parametrize("alias", ["matching", "other channel", "torn"])
def test_mac_pairing_checks_alias_before_key_access(tmp_path, monkeypatch, alias):
    import json

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOSTBOX_HOST", raising=False)
    monkeypatch.delenv("HOSTBOX_URL", raising=False)
    config = {"message": connect.mac.MADE, "portForwards": connect.mac.FORWARDS}
    vm = {"name": connect.mac.NAME, "status": "Running", "config": config}
    address = f"http://localhost:{connect.mac.PORT}/"
    channel = {} if alias == "other channel" else {"lima": connect.mac.NAME}
    hosts.save("local", address, "hba_fixture", "id", **channel)
    if alias == "torn":
        hosts.path_of("local").write_text("invalid")
    monkeypatch.setattr(connect.tunnel, "ran", lambda _: (0, json.dumps(vm), ""))
    monkeypatch.setattr(connect, "on_the_mac", Mock())
    args = build().parse_args(["connect", "local"])
    if alias == "matching":
        connect.joined(args)
        connect.on_the_mac.assert_called_once()
        return
    with pytest.raises(client.HostboxError):
        connect.joined(args)
    connect.on_the_mac.assert_not_called()


@pytest.mark.parametrize("status, output", [(None, ""), (1, ""), (1, "vm"), (0, "")])
@pytest.mark.parametrize("saved_vm", [True, False])
def test_inventory_failure_never_retargets_a_saved_vm(
    tmp_path, monkeypatch, status, output, saved_vm
):
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    if saved_vm:
        hosts.save(
            "local", client.DEFAULT_URL, "hba_fixture", "id", lima=connect.mac.NAME
        )
    if output == "vm":
        import json

        config = {"message": connect.mac.MADE, "portForwards": connect.mac.FORWARDS}
        output = json.dumps({"name": connect.mac.NAME, "config": config})
    monkeypatch.setattr(connect.tunnel, "ran", lambda _: (status, output, "private"))
    native = Mock()
    native.host.return_value = {"installId": "id"}
    native.create_token.return_value = {"token": "hba_fixture"}
    monkeypatch.setattr(client.Client, "from_env", Mock(return_value=native))
    monkeypatch.setattr(connect, "on_the_mac", Mock(side_effect=AssertionError))
    monkeypatch.setattr(connect, "saved_as", Mock())
    args = build().parse_args(["connect", "local"])
    if saved_vm:
        with pytest.raises(client.HostboxError, match="cannot verify") as error:
            connect.joined(args)
        assert "private" not in str(error.value)
        client.Client.from_env.assert_not_called()
        connect.saved_as.assert_not_called()
    else:
        connect.joined(args)
        client.Client.from_env.assert_called_once_with(local=True)
        connect.saved_as.assert_called_once()


@pytest.mark.parametrize("inventory", ["native", "vm"])
def test_torn_local_entry_needs_repair_before_reconnect(
    tmp_path, monkeypatch, capsys, inventory
):
    import json

    from hostbox.cli.main import main

    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    path = hosts.path_of("local")
    path.parent.mkdir(parents=True)
    torn = 'token = "hba_fixture"\naddress = "https://private.example'
    path.write_text(torn)
    vm = {"name": connect.mac.NAME, "config": {"message": connect.mac.MADE}}
    output = json.dumps(vm) if inventory == "vm" else ""
    monkeypatch.setattr(connect.tunnel, "ran", lambda _: (0, output, ""))
    for target, method in ((client.Client, "from_env"), (connect, "on_the_mac"),
                           (connect.keychain, "read"), (client, "stored_token")):
        monkeypatch.setattr(target, method, Mock(side_effect=AssertionError))
    for argv, code in [
        (["ls", "--host", "local"], 4),
        (["connect", "local"], 2),
        (["connect", "local", "--name", "local"], 2),
    ]:
        assert main(argv) == code
        said = capsys.readouterr().err
        assert str(path) in said and "restore" in said
        assert "hostbox connect local" in said
        hidden = ("--name", "delete", "hba_fixture", "private.example")
        assert all(s not in said for s in hidden)
        assert path.read_text() == torn
