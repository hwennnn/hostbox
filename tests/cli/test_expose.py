import json
import os
import shlex
import stat
import tomllib

import httpx
import pytest
from cli_rig import Rig

from hostbox.daemon import host_from

NAME = "devbox.tail1234.ts.net"
STATUS = {"BackendState": "Running", "Self": {"DNSName": f"{NAME}."}}
FAKE = """#!/bin/sh
echo "$@" >> {log}
if [ "$1" = status ]; then /bin/cat {status}; exit 0; fi
{serve}
"""


@pytest.fixture
def rig(tmp_path):
    home = tmp_path / "test home"
    home.mkdir()
    return Rig(home)


def tailscale(rig, status=STATUS, serve="exit 0"):
    folder = rig.home / "bin"
    folder.mkdir(exist_ok=True)
    (folder / "status.json").write_text(json.dumps(status))
    fake = folder / "tailscale"
    fake.write_text(
        FAKE.format(
            log=shlex.quote(str(folder / "log")),
            status=shlex.quote(str(folder / "status.json")),
            serve=serve,
        )
    )
    fake.chmod(0o755)
    return folder


def expose(rig, folder):
    return rig("host", "expose", PATH=str(folder))


def calls(folder):
    return (folder / "log").read_text().splitlines()


def config(rig):
    return rig.home / ".hostbox/config.toml"


def test_expose_serves_inside_the_tailnet_and_allows_the_name(rig):
    folder = tailscale(rig)
    done = expose(rig, folder)
    assert done.returncode == 0, done.stderr
    assert calls(folder) == ["status --json", "serve --bg 8817"]
    assert host_from(tomllib.loads(config(rig).read_text())).allowed_hosts == (NAME,)
    assert f"hostbox connect https://{NAME}" in done.stdout
    assert "Restart hostboxd" in done.stdout


def test_expose_edits_the_config_hostboxd_reads(rig, tmp_path):
    rig.given = {"HOSTBOX_CONFIG_DIR": str(tmp_path / "install")}
    assert expose(rig, tailscale(rig)).returncode == 0
    assert NAME in (tmp_path / "install/config.toml").read_text()
    assert not config(rig).exists()


def test_expose_never_funnels(rig):
    folder = tailscale(rig)
    expose(rig, folder)
    expose(rig, folder)
    assert not [call for call in calls(folder) if "funnel" in call]


def test_expose_keeps_the_config_and_runs_twice_the_same(rig):
    config(rig).parent.mkdir()
    config(rig).write_text(
        '# mine\n[pool]\nmax_instances = 9\n\n[server]\nallowed_hosts = ["a.example"]\n'
    )
    folder = tailscale(rig)
    assert expose(rig, folder).returncode == 0
    again = expose(rig, folder)
    assert again.returncode == 0
    assert "Restart hostboxd" not in again.stdout
    text = config(rig).read_text()
    assert text.startswith("# mine\n")
    assert tomllib.loads(text) == {
        "pool": {"max_instances": 9},
        "server": {"allowed_hosts": ["a.example", NAME]},
    }


def test_expose_adds_to_a_server_table_with_no_names(rig):
    config(rig).parent.mkdir()
    config(rig).write_text("[server]\n\n[pool]\nmax_instances = 9\n")
    assert expose(rig, tailscale(rig)).returncode == 0
    assert tomllib.loads(config(rig).read_text()) == {
        "server": {"allowed_hosts": [NAME]}, "pool": {"max_instances": 9},
    }  # fmt: skip


def test_a_config_it_cannot_edit_is_left_alone(rig):
    config(rig).parent.mkdir()
    before = '[server]\nallowed_hosts = [\n  "a.example",\n]\n'
    config(rig).write_text(before)
    done = expose(rig, tailscale(rig))
    assert done.returncode == 1
    assert "allowed_hosts" in done.stderr
    assert config(rig).read_text() == before


@pytest.mark.parametrize(
    "before",
    [
        '[server]\nallowed_hosts = "a.example"\n', "[server]\nallowed_hosts = 5\n",
        "server = 5\n", '[server]\nallowed_hosts = [1]\n',
    ],
)  # fmt: skip
def test_a_config_of_the_wrong_shape_serves_nothing(rig, before):
    config(rig).parent.mkdir()
    config(rig).write_text(before)
    folder = tailscale(rig)
    done = expose(rig, folder)
    assert done.returncode == 1
    assert "Traceback" not in done.stderr
    assert calls(folder) == ["status --json"]
    assert config(rig).read_text() == before


def test_the_edit_touches_only_the_names(rig):
    before = (
        '[server]\r\nallowed_hosts = ["b\\u00fccher.example"] # do not remove\r\n'
    )
    config(rig).parent.mkdir()
    config(rig).write_bytes(before.encode())
    assert expose(rig, tailscale(rig)).returncode == 0
    after = config(rig).read_bytes().decode()
    assert after == before.replace(
        '.example"]', f'.example", "{NAME}"]'
    )  # fmt: skip


def test_a_folder_it_cannot_write_serves_nothing(rig):
    config(rig).parent.mkdir()
    config(rig).write_text("[pool]\nmax_instances = 9\n")
    folder = tailscale(rig)
    config(rig).parent.chmod(0o500)
    try:
        done = expose(rig, folder)
    finally:
        config(rig).parent.chmod(0o700)
    assert done.returncode == 1
    assert "Traceback" not in done.stderr
    assert calls(folder) == ["status --json"]


def test_a_config_keeps_its_mode_and_no_temporary_is_left(rig):
    config(rig).parent.mkdir()
    config(rig).write_text("[pool]\nmax_instances = 9\n")
    config(rig).chmod(0o640)
    assert expose(rig, tailscale(rig)).returncode == 0
    assert stat.S_IMODE(config(rig).stat().st_mode) == 0o640
    assert [p.name for p in config(rig).parent.iterdir()] == ["config.toml"]


def test_no_tailscale_changes_nothing_and_says_so(rig):
    folder = rig.home / "empty"
    folder.mkdir()
    done = expose(rig, folder)
    assert done.returncode == 1
    assert "tailscale" in done.stderr.lower()
    assert not config(rig).exists()


def test_tailscale_stopped_serves_nothing(rig):
    folder = tailscale(rig, {"BackendState": "Stopped", "Self": {"DNSName": ""}})
    done = expose(rig, folder)
    assert done.returncode == 1
    assert calls(folder) == ["status --json"]
    assert not config(rig).exists()


def test_a_device_with_no_tailnet_name_serves_nothing(rig):
    folder = tailscale(rig, {"BackendState": "Running", "Self": {"DNSName": ""}})
    assert expose(rig, folder).returncode == 1
    assert calls(folder) == ["status --json"]


@pytest.mark.parametrize(
    "status",
    [
        [], {"BackendState": "Running", "Self": None}, {},
        {"BackendState": "Running", "Self": {"DNSName": None}},
    ],
)  # fmt: skip
def test_a_strange_status_serves_nothing(rig, status):
    folder = tailscale(rig, status)
    done = expose(rig, folder)
    assert done.returncode == 1
    assert "Traceback" not in done.stderr
    assert calls(folder) == ["status --json"]


def test_a_broken_config_is_a_message_and_nothing_is_served(rig):
    config(rig).parent.mkdir()
    config(rig).write_text("[server\n")
    folder = tailscale(rig)
    done = expose(rig, folder)
    assert done.returncode == 1
    assert "Traceback" not in done.stderr
    assert calls(folder) == ["status --json"]


def test_serve_failing_leaves_the_config_and_shows_why(rig):
    folder = tailscale(rig, serve='echo "HTTPS is off" >&2; exit 1')
    done = expose(rig, folder)
    assert done.returncode == 1
    assert "HTTPS is off" in done.stderr
    assert [p.name for p in config(rig).parent.iterdir()] == []


def test_after_a_restart_hostboxd_answers_the_name_and_no_other(rig):
    assert expose(rig, tailscale(rig)).returncode == 0
    rig.up()
    try:
        allowed = httpx.get(f"{rig.url}/healthz", headers={"Host": NAME})
        other = httpx.get(f"{rig.url}/healthz", headers={"Host": "evil.ts.net"})
    finally:
        rig.stop()
    assert (allowed.status_code, other.status_code) == (200, 403)


def test_the_edit_reaches_the_disk_before_its_name(tmp_path, monkeypatch, synced):
    from hostbox.cli import expose as exposing

    path = tmp_path / "hostbox/config.toml"
    path.parent.mkdir()
    path.write_text("[pool]\nmax_instances = 9\n")
    (path.parent / ".config.toml.new").write_text("what a cut left")
    said = {"status": json.dumps(STATUS), "serve": ""}
    monkeypatch.setattr(exposing, "tailscale", lambda *argv: said[argv[0]])
    renamed, real = [], os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: renamed.append(a) or real(a, b))
    exposing.expose(path)
    assert synced == ["fsync file", "rename", "fsync folder"]
    # The one temporary name the installer knows as what a cut left of its own.
    assert [os.path.basename(name) for name in renamed] == [".config.toml.new"]
    assert host_from(tomllib.loads(path.read_text())).allowed_hosts == (NAME,)
    assert [p.name for p in path.parent.iterdir()] == ["config.toml"]


def test_a_refusal_quoting_tailscale_has_no_control_character(rig):
    said = "printf 'no\\033[0m\\nhostbox is exposed.' >&2; exit 1"
    folder = tailscale(rig, serve=said)
    done = expose(rig, folder)
    assert done.returncode == 1 and "\x1b" not in done.stderr
    assert done.stderr.count("\n") == 1, done.stderr
