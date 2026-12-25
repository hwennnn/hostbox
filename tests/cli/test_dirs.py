import json
import os
from pathlib import Path

import pytest
from cli_rig import Rig
from test_up_down import alive, detach, gone

from hostbox.dirs import Dirs, dirs
from hostbox.lock import holder

NAMES = ("HOSTBOX_CONFIG_DIR", "HOSTBOX_DATA_DIR", "HOSTBOX_RUN_DIR")
needs_a_user = pytest.mark.skipif(os.geteuid() == 0, reason="root reads everything")


def placed(root):
    found = {name: root / name.lower() for name in NAMES}
    for path in found.values():
        path.mkdir(parents=True)
    return {name: str(path) for name, path in found.items()}


@pytest.fixture
def rig(tmp_path):
    given = placed(tmp_path / "install")
    rig = Rig(tmp_path, **given)
    rig.config = Path(given["HOSTBOX_CONFIG_DIR"])
    rig.run = Path(given["HOSTBOX_RUN_DIR"])
    yield rig
    rig.run.chmod(0o700)
    if (pid := holder(rig.run / "hostboxd.pid")) is not None:
        os.kill(pid, 15)


def test_the_client_finds_the_token_of_a_hostboxd_in_other_directories(rig):
    detach(rig)
    assert not (rig.home / ".hostbox").exists()
    assert (rig.config / "token").exists()
    assert rig("ls").returncode == 0, rig("ls").stderr


def test_down_stops_a_hostboxd_in_other_directories(rig):
    pid = detach(rig)
    stopped = rig("down")
    assert stopped.returncode == 0, stopped.stderr
    assert "hostboxd stopped" in stopped.stdout
    assert gone(pid)


def test_down_never_calls_a_hostboxd_that_answers_not_running(rig, tmp_path):
    pid = detach(rig)
    elsewhere = placed(tmp_path / "elsewhere")
    token = (rig.config / "token").read_text()
    failed = rig("down", HOSTBOX_TOKEN=token, **elsewhere)
    assert failed.returncode == 1
    assert "nothing stopped" in failed.stderr
    assert "not running" not in failed.stdout
    assert alive(pid)


@needs_a_user
def test_a_token_this_user_cannot_read_is_a_clear_auth_failure(rig):
    detach(rig)
    (rig.config / "token").chmod(0)
    failed = rig("ls")
    assert failed.returncode == 3
    assert "Traceback" not in failed.stderr
    assert str(rig.config / "token") in failed.stderr
    for fix in ("hostbox group", "new login", "sg hostbox", "HOSTBOX_HOST"):
        assert fix in failed.stderr
    body = json.loads(rig("ls", "--json").stdout)["error"]
    assert body["code"] == "permission_denied"


@needs_a_user
def test_doctor_reads_no_token(rig):
    (rig.config / "token").write_text("hbo_t")
    (rig.config / "token").chmod(0)
    probed = rig("doctor", "--json")
    assert probed.returncode in (0, 1), probed.stderr
    assert "ready" in json.loads(probed.stdout)


@needs_a_user
def test_a_token_in_a_closed_directory_is_not_a_missing_token(rig):
    detach(rig)
    rig.config.chmod(0)
    failed = rig("ls")
    rig.config.chmod(0o700)
    assert failed.returncode == 3
    assert "hostbox group" in failed.stderr


@needs_a_user
@pytest.mark.parametrize("closed", ["file", "directory"])
def test_down_without_access_to_the_lock_says_so_and_stops_nothing(rig, closed):
    pid = detach(rig)
    token = (rig.config / "token").read_text()
    (rig.run if closed == "directory" else rig.run / "hostboxd.pid").chmod(0)
    failed = rig("down", HOSTBOX_TOKEN=token)
    rig.run.chmod(0o700)
    (rig.run / "hostboxd.pid").chmod(0o600)
    assert failed.returncode == 3
    assert "Traceback" not in failed.stderr
    assert "no access" in failed.stderr and "sudo" not in failed.stderr
    assert "not running" not in failed.stdout
    assert alive(pid)


def test_holder_writes_nothing_to_a_lock_nobody_holds(tmp_path):
    path = tmp_path / "pid"
    path.write_text("1")
    assert holder(path) is None
    assert path.read_text() == "1"


@pytest.fixture
def no_variables(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_without_an_install_every_directory_is_in_home(no_variables, monkeypatch):
    monkeypatch.setattr("hostbox.dirs.INSTALL", Dirs(*[no_variables / "none"] * 3))
    assert dirs() == Dirs(*[no_variables / ".hostbox"] * 3)


def test_an_install_is_found_with_no_variables_set(no_variables, monkeypatch):
    install = Dirs(no_variables / "e", no_variables / "v", no_variables / "r")
    install.config.mkdir(mode=0)
    monkeypatch.setattr("hostbox.dirs.INSTALL", install)
    assert dirs() == install


def test_a_variable_beats_an_install(no_variables, monkeypatch):
    install = Dirs(no_variables / "e", no_variables / "v", no_variables / "r")
    install.config.mkdir()
    monkeypatch.setattr("hostbox.dirs.INSTALL", install)
    monkeypatch.setenv("HOSTBOX_RUN_DIR", "/elsewhere")
    assert dirs() == Dirs(install.config, install.data, Path("/elsewhere"))
