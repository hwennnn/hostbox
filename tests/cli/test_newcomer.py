import json
from argparse import Namespace
from unittest.mock import Mock

import pytest

from hostbox.cli import commands, hints, main
from hostbox.client.client import HostboxError, made_here
from hostbox.client.hosts import same_server
from hostbox.dirs import Dirs


@pytest.mark.parametrize("names", [["a"], ["a", "id1", "a"], ["a", "b"]])
def test_delete_keeps_the_confirmed_identity(monkeypatch, names, capsys):
    ids = {"a": "id1", "id1": "id1", "b": "id2"}
    client = Mock()
    client.machine.side_effect = lambda name: {"id": ids[name]}
    client.delete.side_effect = lambda name, confirm: {
        "id": name,
        "state": "deleted",
        "name": name,
    }

    def replace(args, what):
        ids["a"] = "replacement"
        return True

    monkeypatch.setattr(commands, "confirmed", replace)
    args = Namespace(machine=names, json=True, no_wait=False)
    assert commands.rm(client, args) == 0
    expected = ["id1", "id2"] if "b" in names else ["id1"]
    assert [(c.args[0], c.kwargs["confirm"]) for c in client.delete.call_args_list] == [
        (i, i) for i in expected
    ]
    result = json.loads(capsys.readouterr().out)
    assert (
        [r["id"] for r in result] == expected
        if len(names) > 1
        else result["id"] == "id1"
    )


def test_multi_delete_preserves_partial_results(capsys):
    client = Mock()
    client.machine.side_effect = lambda name: {"id": name}
    client.delete.side_effect = [
        {"id": "a", "name": "a", "state": "deleted"},
        HostboxError(made_here("not_found", "gone", False), 404),
    ]
    args = Namespace(machine=["a", "b", "c"], json=True, yes=True, no_wait=True)
    assert commands.rm(client, args) == 4
    first, failed = json.loads(capsys.readouterr().out)
    assert first["id"] == "a" and failed["id"] == "b"
    assert failed["error"]["code"] == "not_found" and client.delete.call_count == 2


@pytest.mark.parametrize("url", ["http://loopback:8817", "http://localhost:8817/proxy"])
def test_mac_guard_rejects_another_endpoint(url):
    here = "http://127.0.0.1:8817"
    assert same_server(here, "http://localhost:8817/")
    assert not same_server(here, url)


@pytest.mark.parametrize("host", ["remote", None])
def test_unproven_target_never_suggests_local_sudo(host, monkeypatch, tmp_path):
    monkeypatch.setattr(hints, "INSTALL", Dirs(tmp_path, tmp_path, tmp_path))
    for key in ("HOSTBOX_URL", "HOSTBOX_HOST", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    if host is None:
        monkeypatch.setenv("HOSTBOX_URL", "https://remote.example")
    args = Namespace(command="create", host=host, chosen=host)
    argv = ["create", "--host", "remote"] if host else ["create"]
    typed = main.as_root(argv, host)
    assert "sudo" not in typed
    for code, message in [
        ("permission_denied", "a token of scope own"),
        ("quota_exceeded", "machine limit"),
        ("invalid_key", "wrong"),
        ("host_unavailable", "cannot reach hostboxd at URL"),
    ]:
        error = HostboxError(made_here(code, message, False))
        assert "sudo" not in hints.lines(error, args, typed)
        assert "sudo" not in hints.lines(error, args, "sudo hostbox create")


def test_only_a_known_installed_endpoint_gets_a_sudo_hint(monkeypatch, tmp_path):
    from hostbox import dirs
    from hostbox.client.client import DEFAULT_URL

    installed = Dirs(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(dirs, "INSTALL", installed)
    monkeypatch.setattr(main, "dirs", lambda: installed)
    for key in ("HOSTBOX_URL", "HOSTBOX_HOST", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    url = tmp_path / "hostboxd.url"
    assert not main.as_root(["audit"], None)
    url.write_text("http://localhost:9000")
    assert not main.as_root(["audit"], None)
    url.write_text(DEFAULT_URL)
    assert not main.as_root(["audit"], "default-remote")
    assert main.as_root(["audit"], None) == "sudo hostbox audit"


@pytest.mark.parametrize("selection", ["flag", "default", "env"])
def test_permission_error_keeps_remote_target(monkeypatch, tmp_path, capsys, selection):
    from contextlib import nullcontext

    from hostbox.client import hosts

    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("HOSTBOX_URL", "HOSTBOX_HOST", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(hints, "INSTALL", Dirs(tmp_path, tmp_path, tmp_path))
    argv = ["ls"]
    if selection == "env":
        monkeypatch.setenv("HOSTBOX_URL", "https://remote.example")
    else:
        hosts.save("remote", "https://remote.example", "fixture", "fixture")
        if selection == "flag":
            argv += ["--host", "remote"]
    client = Mock(sent="env")
    client.machines.side_effect = HostboxError(
        made_here("permission_denied", "a token of scope own may not call this", False),
        403,
    )

    def reach(name, typed, agent):
        assert name == (None if selection == "env" else "remote")
        assert not typed
        return nullcontext(client)

    monkeypatch.setattr(hosts, "reach", reach)
    monkeypatch.setattr(main.signal, "signal", lambda *_: None)
    assert main.main(argv) == 3
    said = capsys.readouterr().err
    assert "owner of the selected host" in said and "sudo" not in said


@pytest.mark.parametrize("command", ["create", "suspend"])
@pytest.mark.parametrize(("host", "url", "selector"), [
    ("lab", None, "--host lab"),
    (None, "http://127.0.0.1:8931", "HOSTBOX_URL=http://127.0.0.1:8931"),
    (None, "https://user:secret@private.example/a?key=secret", None),
    (None, "https://private.example", None),
    ("lab", "https://private.example", "--host lab"),
])  # fmt: skip
def test_destructive_hint_keeps_target(monkeypatch, command, host, url, selector):
    monkeypatch.setenv("HOSTBOX_HOST", host or "")
    monkeypatch.setenv("HOSTBOX_URL", url or "")
    monkeypatch.setenv("HOSTBOX_TOKEN", "secret")
    args = Namespace(command=command, machine="a;echo hi", chosen=host, host=None)
    code = "quota_exceeded" if command == "create" else "unsupported_on_runtime"
    error = HostboxError(made_here(code, "machine limit", False))
    said = hints.lines(error, args, "")
    assert "secret" not in said and "private.example" not in said
    verb = "hostbox rm" if command == "create" else "hostbox stop"
    if selector:
        assert selector in said and verb in said
        if command == "suspend":
            assert "'a;echo hi'" in said
    else:
        assert verb not in said


def test_json_confirmation_goes_to_stderr(monkeypatch, capsys):
    import io

    stream = io.StringIO("yes\n")
    monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.setattr("sys.stdin", stream)
    client = Mock()
    client.machine.side_effect = lambda name: {"id": name}
    client.delete.side_effect = lambda name, confirm: {"id": name}
    args = Namespace(machine=["a", "b"], json=True, yes=False)
    assert commands.rm(client, args) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == [{"id": "a"}, {"id": "b"}]
    assert "Delete a, b" in err


def test_unavailable_hint_distinguishes_lab_and_install(monkeypatch, tmp_path):
    from pathlib import Path

    monkeypatch.setattr(hints, "INSTALL", Dirs(tmp_path, tmp_path, tmp_path))
    for key in ("HOSTBOX_URL", "HOSTBOX_HOST", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    args = Namespace(command="ls", chosen=None, host=None)
    message = "cannot reach hostboxd at http://127.0.0.1:8931"
    error = HostboxError(made_here("host_unavailable", message, True))
    assert "sudo hostbox host status" in hints.lines(error, args, "sudo hostbox ls")
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:8931")
    line = hints.lines(error, args, "")
    assert "hostbox hosts ls" in line and "sudo" not in line
    guide = Path(__file__).parents[2] / "docs/guide/10-the-host.md"
    assert line in guide.read_text()


@pytest.mark.parametrize("url", [
    "http://localhost:8817/", "http://127.0.0.1:8817/", "http://localhost:8817",
    "http://loopback:8817", "http://localhost:8817/other", "http://localhost:8818",
])  # fmt: skip
def test_service_down_compares_actual_endpoints(url, tmp_path, monkeypatch):
    from hostbox.cli import service

    monkeypatch.setenv("HOSTBOX_URL", url)
    monkeypatch.setenv("HOSTBOX_TOKEN", "fixture")
    monkeypatch.setattr(service, "dirs", lambda: Dirs(tmp_path, tmp_path, tmp_path))
    monkeypatch.setattr(service, "holder", Mock(side_effect=[123, None]))
    monkeypatch.setattr("hostbox.client.client.holder", lambda _: 123)
    monkeypatch.delenv("HOSTBOX_HOST", raising=False)
    (tmp_path / "hostboxd.pid").write_text("123")
    signal = Mock()
    monkeypatch.setattr(service.os, "kill", signal)
    (tmp_path / "hostboxd.url").write_text("http://127.0.0.1:8817")
    accepted = url in {
        "http://localhost:8817/", "http://127.0.0.1:8817/", "http://localhost:8817"
    }
    args = Namespace(keep=True, json=False)
    assert service.down(None, args) == (0 if accepted else 2)
    assert signal.call_count == int(accepted)


@pytest.mark.parametrize("target", ["remote", None, "."])
def test_queue_does_not_direct_a_stop_to_the_default(target, monkeypatch, capsys):
    monkeypatch.setenv("HOSTBOX_HOST", "other")
    client = Mock()
    client.wait.return_value = {"state": "queued"}
    client.pool.side_effect = HostboxError(made_here("permission_denied", "", False))
    client.settle.return_value = {"name": "m", "state": "running"}
    args = Namespace(chosen=target, json=False)
    commands.report(client, args, {"machineId": "m"})
    said = capsys.readouterr().err
    assert "no room yet" in said and "hostbox stop" not in said


@pytest.mark.parametrize("selector", ["remote", "", "local"])
def test_diagnostic_cleanup_advice_avoids_a_different_default(
    selector, monkeypatch, capsys
):
    from hostbox.cli import doctor, host, template
    from hostbox.host.box import Failed

    monkeypatch.setenv("HOSTBOX_HOST", selector)
    monkeypatch.setenv("HOSTBOX_URL", "https://private.example" if not selector else "")
    missing = {"snapshots": [{"name": "lost", "state": "missing"}]}
    monkeypatch.setattr(doctor, "answer", lambda *_: missing)
    assert "snapshot rm" not in doctor.missing(None)[0].said
    assert "docker volume rm" not in doctor.NOT_ITS_OWN
    assert "docker rm" not in doctor.older_holders_said({"count": 1})
    assert "snapshot rm" not in doctor.NO_ROOM and "--yes" not in doctor.ORPHANS
    monkeypatch.setattr(template, "owner", Mock(side_effect=OSError("offline")))
    template.reclaim(None, "dev")
    assert "--yes" not in capsys.readouterr().err
    monkeypatch.setattr(host, "accepted", lambda *_: {"machineId": "fixture"})
    client = Mock()
    client.settle.side_effect = [{"state": "running"}, {"state": "running"}]
    client.exec.return_value = {"exitCode": 0}
    with pytest.raises(Failed) as error:
        host.self_test(client)
    assert "fixture" in str(error.value) and "hostbox rm" not in str(error.value)
