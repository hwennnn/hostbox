from argparse import Namespace
from unittest.mock import Mock

import pytest

from hostbox import dirs
from hostbox.cli import doctor, host, service, template
from hostbox.client import client
from hostbox.host.box import Box

URL = "http://127.0.0.1:9012"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    box = Box(ready=Mock(), root=tmp_path)
    where = dirs.Dirs(*(box.at(str(p)) for p in dirs.INSTALL))
    for path in where:
        path.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(dirs, "INSTALL", where)
    for key in (*dirs.NAMES, "HOSTBOX_URL", "HOSTBOX_HOST", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(host, "read", Mock(return_value="hbo_fixture"))
    monkeypatch.setattr(client.Client, "request", Mock(side_effect=AssertionError))
    monkeypatch.setattr(client, "holder", Mock(return_value=123))
    monkeypatch.setattr(service, "holder", Mock(side_effect=[123, None]))
    monkeypatch.setattr(service.os, "kill", Mock())
    (where.run / "hostboxd.pid").write_text("123")
    (where.run / "hostboxd.url").write_text(URL)
    return box, where


def test_installed_admin_uses_recorded_port(installed, monkeypatch):
    box, _ = installed
    monkeypatch.setenv("HOSTBOX_URL", "https://other.example")
    selected = host.owner(box)
    assert (selected.url, selected.token) == (URL, "hbo_fixture")


@pytest.mark.parametrize("case", ["absent", "stale", "denied", "malformed"])
def test_installed_probes_fail_closed(installed, case, capsys):
    box, where = installed
    if case == "absent":
        (where.run / "hostboxd.url").unlink()
    elif case == "stale":
        client.holder.return_value = None
    elif case == "denied":
        client.holder.side_effect = PermissionError()
    else:
        (where.run / "hostboxd.url").write_text("https://private.example")
    assert host.held(box) is None
    assert doctor.answer(box, "/v1/pool") is None
    assert doctor.named(box) == ([], [])
    template.reclaim(box, "base")
    assert "verify" in capsys.readouterr().err
    host.read.assert_not_called()
    client.Client.request.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "bad pid", "changed", "during stop"])
def test_shutdown_refuses_unverified_state(installed, case, monkeypatch, capsys):
    _, where = installed
    monkeypatch.setenv("HOSTBOX_URL", URL)
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_fixture")
    if case == "missing":
        (where.run / "hostboxd.url").unlink()
    elif case == "bad pid":
        service.holder.side_effect = ValueError()
    elif case == "changed":
        client.holder.side_effect = [123, 123, 456, 456]

    def moving(_):
        client.holder.return_value = 456
        return []

    monkeypatch.setattr(service, "moving", moving)
    assert service.down(None, Namespace(keep=case != "during stop", json=False)) != 0
    assert "nothing stopped" in capsys.readouterr().err
    service.os.kill.assert_not_called()


@pytest.mark.parametrize("change", ["none", "conflict", "tamper", "new config"])
def test_split_daemon_publishes_its_config_binding(installed, monkeypatch, change):
    import os

    _, where = installed
    for key, path in zip(dirs.NAMES, where, strict=True):
        monkeypatch.setenv(key, str(path))
    custom = where.config.parent / "custom"
    custom.mkdir()
    where = where._replace(config=custom)
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(custom))
    client.holder.return_value = os.getpid()
    where.publish(URL)
    read = Mock(return_value="hbo_fixture")
    monkeypatch.setattr(client, "stored_token", read)
    if change == "none":
        paired = client.Client.from_env(local=True)
        assert (paired.url, paired.token) == (URL, "hbo_fixture")
        return
    if change == "conflict":
        monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(dirs.INSTALL.config))
    elif change == "tamper":
        (where.run / "hostboxd.url").write_text("http://127.0.0.1:9000")
    else:
        custom.rename(custom.with_name("previous"))
        custom.mkdir()
    with pytest.raises(client.HostboxError):
        client.Client.from_env(local=True)
    read.assert_not_called()


def test_admin_discards_credential_if_daemon_changes_during_read(installed):
    box, _ = installed
    client.holder.side_effect = [123, 123, 456, 456]
    with pytest.raises(OSError):
        host.owner(box)
    client.Client.request.assert_not_called()


def test_no_lock_never_sends_supplied_key(installed, monkeypatch):
    service.holder.side_effect = [None]
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_fixture")
    monkeypatch.setenv("HOSTBOX_URL", URL)
    probe = Mock(return_value=True)
    monkeypatch.setattr(service, "answers", probe)
    assert service.down(None, Namespace(keep=True, json=False)) != 0
    assert probe.call_args.args[0].token is None
    service.os.kill.assert_not_called()


@pytest.mark.parametrize("value", [b"", b"-1", b"0", b"999999999999", b"bad"])
def test_invalid_pid_in_a_held_lock_is_never_signalled(installed, monkeypatch, value):
    import os

    from hostbox import lock

    _, where = installed
    path = where.run / "hostboxd.pid"
    fd = lock.hold(path)
    try:
        path.write_bytes(value)
        monkeypatch.setattr(service, "holder", lock.holder)
        assert service.down(None, Namespace(keep=True, json=False)) == 2
        service.os.kill.assert_not_called()
    finally:
        os.close(fd)


@pytest.mark.parametrize("keep", [True, False])
def test_verified_shutdown_with_matching_local_selection(installed, monkeypatch, keep):
    import signal

    from hostbox.client import hosts

    hosts.save("dev", "http://localhost:9012/", "hba_fixture", "id", scope="host")
    monkeypatch.setenv("HOSTBOX_HOST", "dev")
    monkeypatch.setenv("HOSTBOX_URL", URL)
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_fixture")
    moving = Mock(return_value=[])
    monkeypatch.setattr(service, "moving", moving)
    assert service.down(None, Namespace(keep=keep, json=False)) == 0
    assert moving.call_count == int(not keep)
    service.os.kill.assert_called_once_with(123, signal.SIGTERM)


@pytest.mark.parametrize("answering", [True, False])
def test_no_pid_probes_default_without_credentials(installed, monkeypatch, answering):
    _, where = installed
    (where.run / "hostboxd.pid").unlink()
    service.holder.side_effect = [None]
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_fixture")
    monkeypatch.setattr(client, "stored_token", Mock(side_effect=AssertionError))
    seen = []

    def request(self, method, path, *, budget, timeout):
        seen.append((self.url, self.token, method, path, budget))
        assert 0 < timeout <= 5
        if not answering:
            raise client.HostboxError(client.made_here("host_unavailable", "", True))
        return {"status": "ok"}

    monkeypatch.setattr(client.Client, "request", request)
    assert service.down(None, Namespace(keep=True, json=False)) == int(answering)
    assert seen == [(client.DEFAULT_URL, None, "GET", "/healthz", 0)]
    service.os.kill.assert_not_called()
    client.stored_token.assert_not_called()
