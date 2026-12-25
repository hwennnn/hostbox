import gzip
import json
import os
import time

import pytest
from install_fakes import FACTS
from test_after_a_cut import said

from hostbox.host import install as host
from hostbox.host import working

VERSION = "0.4.1"
TARBALL = f"hostbox-{VERSION}-linux-amd64.tar.gz"
UNPACKED = f"hostbox-{VERSION}-linux-amd64"


@pytest.fixture
def tmp(machine):
    (machine.root / "tmp").mkdir()
    return machine.root / "tmp"


def checked(tmp, name="tmpab12cd_9"):
    """What the older release's TemporaryDirectory held for the check."""
    folder = tmp / name
    folder.mkdir(mode=0o700)
    (folder / TARBALL).write_bytes(gzip.compress(b"release" * 1000))
    (folder / "SHA256SUMS").write_text(f"{'0' * 64}  {TARBALL}\n")
    return folder


def unpacked(tmp, name="tmpzz34yy_1"):
    folder = tmp / name
    folder.mkdir(mode=0o700)
    (folder / UNPACKED / "bin").mkdir(parents=True)
    (folder / UNPACKED / "manifest.json").write_text(json.dumps({"version": VERSION}))
    return folder


def named(box, now=None, owner=None):
    later = time.time() + 2 * 3600 if now is None else now
    found = working.older_copies(box, later, os.getuid() if owner is None else owner)
    return set(found)


def test_both_shapes_an_older_release_left_are_named(box, tmp):
    assert named(box) == set()
    copies = {checked(tmp), unpacked(tmp)}
    assert named(box) == copies
    assert named(box, owner=os.getuid() + 1) == set()  # another owner's


def near_misses(tmp, outside):
    sums, inner = checked(tmp, "tmpaaaaaa01"), unpacked(tmp, "tmpaaaaaa02")
    (sums / "notes.txt").write_text("mine\n")
    (inner / "notes.txt").write_text("mine\n")
    (checked(tmp, "tmpaaaaaa03") / "SHA256SUMS").unlink()
    (checked(tmp, "tmpaaaaaa04") / "SHA256SUMS").write_text("0  other.tar.gz\n")
    (checked(tmp, "tmpaaaaaa05") / TARBALL).write_bytes(b"not gzip")
    linked = checked(tmp, "tmpaaaaaa06") / TARBALL
    linked.unlink()
    linked.symlink_to(checked(outside) / TARBALL)
    (unpacked(tmp, "tmpaaaaaa07") / UNPACKED / "manifest.json").unlink()
    manifest = unpacked(tmp, "tmpaaaaaa08") / UNPACKED / "manifest.json"
    manifest.write_text(json.dumps({"version": "9.9.9"}))
    (tmp / "tmpaaaaaa09").symlink_to(unpacked(outside))
    checked(tmp, "tmpaaaaaa10").chmod(0o755)
    checked(tmp, "hostbox-old")
    second = unpacked(tmp, "tmpaaaaaa11") / f"hostbox-{VERSION}-linux-arm64"
    second.mkdir()
    (unpacked(tmp, "tmpaaaaaa12") / UNPACKED).rename(tmp / "tmpaaaaaa12" / "other")


def test_a_strangers_folder_is_never_named(box, tmp, tmp_path):
    (tmp_path / "outside").mkdir()
    near_misses(tmp, tmp_path / "outside")
    assert named(box) == set()


def test_a_folder_a_running_upgrade_may_be_using_is_not_named(box, tmp):
    """The older release took no lock, so only a folder untouched for an hour."""
    copies = {checked(tmp), unpacked(tmp)}
    assert named(box, now=time.time()) == set()
    assert named(box, now=time.time() + 59 * 60) == set()
    assert named(box, now=time.time() + 61 * 60) == copies


def test_status_and_doctor_name_them_and_hostbox_removes_none(
    box, release, tmp, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    for argv in (["host", "status"], ["doctor"]):
        assert "/tmp" not in said(box, monkeypatch, capsys, *argv)
    copies = sorted(checked(tmp, f"tmpbbbbbb0{n}") for n in range(4))
    copies += sorted(unpacked(tmp, f"tmpcccccc0{n}") for n in range(3))
    (copies[-1] / UNPACKED / "big").write_bytes(b"\0" * 3 * 2**20)
    monkeypatch.setattr(working, "OWNER", os.getuid())
    monkeypatch.setattr(working, "AGE", -60)
    paths = " ".join(f"'{path}'" for path in copies[:5])
    for argv in (["host", "status"], ["doctor"]):
        out = " ".join(said(box, monkeypatch, capsys, *argv).split())
        assert f"left 7 folders of release copies in {tmp}, 3 MiB" in out
        assert f"sudo rm -rf {paths} removes 5 of the 7" in out
        assert str(copies[5]) not in out
    with working.working(box):
        pass
    assert all(path.is_dir() for path in copies)


def test_anything_another_owner_holds_deep_inside_keeps_the_folder_unnamed(
    box, tmp, monkeypatch
):
    folder = unpacked(tmp)
    (folder / UNPACKED / "bin/theirs").write_text("another owner's")
    real = os.lstat

    def lstat(path, **more):
        found = real(path, **more)
        if str(path).endswith("theirs"):
            return os.stat_result((*found[:4], found.st_uid + 1, *found[5:]))
        return found

    assert named(box) == {folder}
    monkeypatch.setattr(os, "lstat", lstat)
    assert named(box) == set()


def test_a_manifest_nested_past_parsing_is_no_copy_and_stops_nothing(box, tmp):
    folder = unpacked(tmp)
    deep = "[" * 100000 + "0" + "]" * 100000
    (folder / UNPACKED / "manifest.json").write_text(deep)
    assert named(box) == set()
