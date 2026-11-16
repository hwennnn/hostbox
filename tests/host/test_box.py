import os
import stat
from pathlib import Path

import pytest

from hostbox.host.box import put

TOKEN = "/etc/hostbox/token"


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_a_secret_is_never_readable_by_others(box, machine, monkeypatch):
    seen, chmod, replace = [], os.chmod, Path.replace

    def watched_chmod(path, mode):
        seen.append(mode_of(path))
        chmod(path, mode)
        seen.append(mode_of(path))

    def watched_replace(path, target):
        seen.append(mode_of(path))
        return replace(path, target)

    monkeypatch.setattr(os, "chmod", watched_chmod)
    monkeypatch.setattr(Path, "replace", watched_replace)
    put(box, TOKEN, "secret", 0o640, "hostbox")
    assert seen == [0o600, 0o640, 0o640]
    assert mode_of(box.at(TOKEN)) == 0o640 and "hostbox" in machine.groups


def test_put_refuses_a_symlink_at_its_temporary_name(box, tmp_path):
    theirs = tmp_path / "theirs"
    theirs.write_text("foreign data")
    box.at(TOKEN).parent.mkdir(parents=True)
    box.at(TOKEN).with_name(".token.new").symlink_to(theirs)
    with pytest.raises(OSError):
        put(box, TOKEN, "secret", 0o640)
    assert theirs.read_text() == "foreign data" and not box.at(TOKEN).exists()


def test_put_syncs_the_file_then_renames_then_syncs_the_folder(box, synced):
    put(box, TOKEN, "secret", 0o640, "hostbox")
    assert synced == ["fsync file", "rename", "fsync folder"]


def test_put_writes_nothing_when_nothing_changed(box):
    assert put(box, TOKEN, "secret", 0o640, "hostbox")
    assert not put(box, TOKEN, "secret", 0o640, "hostbox")


def test_put_replaces_what_a_killed_write_left(box, tmp_path):
    theirs = tmp_path / "theirs"
    theirs.write_text("foreign data")
    stale = box.at(TOKEN).with_name(".token.new")
    stale.parent.mkdir(parents=True)
    stale.hardlink_to(theirs)
    assert put(box, TOKEN, "secret", 0o640)
    assert box.at(TOKEN).read_text() == "secret" and not stale.exists()
    assert theirs.read_text() == "foreign data"


def test_put_clears_a_stale_file_when_the_target_is_already_right(box):
    put(box, TOKEN, "secret", 0o640)
    stale = box.at(TOKEN).with_name(".token.new")
    stale.write_text("sec")
    assert not put(box, TOKEN, "secret", 0o640)
    assert not stale.exists()


def test_put_refuses_a_folder_at_its_temporary_name(box):
    held = box.at(TOKEN).with_name(".token.new")
    held.mkdir(parents=True)
    (held / "data").write_text("foreign data")
    with pytest.raises(OSError):
        put(box, TOKEN, "secret", 0o640)
    assert (held / "data").read_text() == "foreign data"
