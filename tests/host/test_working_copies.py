import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from install_fakes import FACTS
from test_after_a_cut import said
from test_upgrade import packed

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host

HOLD = """
import sys, tempfile, time
from pathlib import Path
from hostbox.cli.host import checked
from hostbox.host.box import Box
root, tarball, digest, tempfile.tempdir = sys.argv[1:]
box = Box(root=Path(root), ready=lambda: None)
with checked(box, Path(tarball), digest, "upgrade"):
    print("holding", flush=True)
    time.sleep(60)
"""
FORM = ".hostbox-release." + "0" * 32


@pytest.fixture
def places(tmp_path, machine, monkeypatch):
    """Where a run may keep its copies: the system's temporary folder and /opt."""
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    (machine.root / "opt").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    return temporary, machine.root / "opt"


def found(places):
    return {path for place in places for path in place.iterdir()}


def held(machine, places, tarball, digest):
    argv = (sys.executable, "-c", HOLD, machine.root, tarball, digest, places[0])
    run = subprocess.Popen(argv, stdout=subprocess.PIPE, text=True)
    assert run.stdout.readline() == "holding\n"
    return run


def killed(run):
    run.kill()
    assert run.wait() == -signal.SIGKILL


def next_run(box, tarball, digest):
    with cli.checked(box, tarball, digest, "upgrade") as (folder, _, _):
        assert (folder / "manifest.json").is_file()


def test_the_next_run_removes_what_a_killed_run_left(box, machine, release, places):
    tarball, digest = packed(release)
    killed(held(machine, places, tarball, digest))
    assert found(places)
    next_run(box, tarball, digest)
    assert found(places) == set()


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGTERM])
def test_a_dropped_session_or_sigterm_removes_the_copies(
    machine, release, places, ending
):
    tarball, digest = packed(release)
    run = held(machine, places, tarball, digest)
    run.send_signal(ending)
    assert run.wait() == -ending
    assert found(places) == set()


def test_a_live_run_keeps_its_copies(box, machine, release, places):
    tarball, digest = packed(release)
    run = held(machine, places, tarball, digest)
    try:
        living = found(places)
        next_run(box, tarball, digest)
        assert found(places) == living
    finally:
        run.kill()
        run.wait()


def test_only_hostboxs_own_folders_are_removed(
    box, machine, release, places, monkeypatch, tmp_path
):
    opt, outside = places[1], tmp_path / "outside"
    (outside / "kept").mkdir(parents=True)
    planted = [opt / ".hostbox-release.1234", opt / f"{FORM}x", opt / "tmpabc"]
    for path in planted:
        path.mkdir()
    planted.append(opt / f"{FORM[:-1]}1")
    planted[-1].symlink_to(outside)
    tarball, digest = packed(release)
    killed(held(machine, places, tarball, digest))
    dead = found(places) - set(planted)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    next_run(box, tarball, digest)  # another user's folder stays
    assert found(places) == set(planted) | dead
    monkeypatch.undo()
    next_run(box, tarball, digest)
    assert found(places) == set(planted) and (outside / "kept").is_dir()


def test_rollback_and_uninstall_remove_them_too(
    box, machine, release, places, monkeypatch
):
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    monkeypatch.setattr(host, "rollback", lambda *_: "0.1.0")
    monkeypatch.setattr(host, "uninstall", lambda *_: [])
    tarball, digest = packed(release)
    for argv in (["host", "upgrade", "--rollback"], ["host", "uninstall"]):
        killed(held(machine, places, tarball, digest))
        assert found(places)
        assert main(argv) == 0
        assert found(places) == set()


def test_status_and_doctor_say_what_is_left(
    box, machine, release, places, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    tarball, digest = packed(release)
    for argv in (["host", "status"], ["doctor"]):
        assert "release copies" not in said(box, monkeypatch, capsys, *argv)
    killed(held(machine, places, tarball, digest))
    copies = next(p for p in places[1].iterdir() if p.name.startswith(".hostbox-r"))
    (copies / "big").write_bytes(b"\0" * 3 * 2**20)
    for argv in (["host", "status"], ["doctor"]):
        out = " ".join(said(box, monkeypatch, capsys, *argv).split())
        assert f"left a folder of release copies in {places[1]}, 3 MiB" in out
    assert Path(copies).is_dir()


def test_a_run_never_sweeps_the_folder_its_own_tarball_is_in(
    box, machine, release, places
):
    """An upgrade's new release reads its tarball from the old CLI's folder, and
    still must when a kill has taken the old CLI and its lock."""
    tarball, digest = packed(release)
    dead = held(machine, places, tarball, digest)
    (folder,) = (path for path in places[1].iterdir())
    inside = next(folder.glob("*.tar.gz"))
    killed(dead)
    next_run(box, inside, digest)
    assert inside.is_file()
    next_run(box, tarball, digest)  # and a run that needs nothing of it removes it
    assert found(places) == set()
