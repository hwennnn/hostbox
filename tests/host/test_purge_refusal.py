"""A purge that refuses names what hostbox did not make, says what to do, exits 1,
and leaves the host as it found it, from either command that purges."""

from dataclasses import replace
from os.path import lexists

import pytest
from install_fakes import FACTS

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import disk
from hostbox.host import install as host
from hostbox.host.plan import Refused

PURGES = {
    "uninstall": ["host", "uninstall", "--purge"],
    "installer": ["host", "install", "--from", "r.tar.gz", "--sha256", "0" * 64,
                  "--purge"],
}  # fmt: skip
ID = "etc/hostbox/install_id"
KEPT = ("var/lib/hostbox-pool.img", "var/lib/hostbox/hostbox.sqlite3", ID,
        "usr/local/bin/hostbox")  # fmt: skip
STRAYS = {
    "etc/hostbox/notes.txt": "/etc/hostbox/notes.txt",
    "etc/hostbox/old/token": "/etc/hostbox/old",
    "run/hostbox/notes.txt": "/run/hostbox/notes.txt",
    "run/hostbox/execs/not-a-token!": "/run/hostbox/execs/not-a-token!",
    "run/hostbox/uids/plain": "/run/hostbox/uids/plain",
    # a name that would forge a line and reset the terminal is printed escaped
    "etc/hostbox/notes\nhostbox is removed.\x1b[0m": (
        "/etc/hostbox/notes\\nhostbox is removed.\\x1b[0m"
    ),
}


@pytest.fixture
def purge(box, machine, release, monkeypatch, capsys):
    host.install(box, release, replace(FACTS, quota_mount=False, data_mounted=False))
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    monkeypatch.setattr(cli, "answers", lambda _: False)
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "host")

    def run(how, name="host"):
        capsys.readouterr()
        machine.calls = []
        code = main([*PURGES[how], "--confirm", name])
        assert machine.changing() == []
        kept = (path for path in KEPT if path != ID or lexists(machine.root / ID))
        assert all(lexists(machine.root / path) for path in kept)
        return code, capsys.readouterr().err.replace(str(machine.root), "")

    return run


@pytest.mark.parametrize("how", PURGES)
@pytest.mark.parametrize("stray", STRAYS)
def test_a_stray_file_is_named_itself_and_the_purge_exits_1(purge, machine, how, stray):
    path = machine.root / stray
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_text("the owner's\n")
    assert purge(how) == (1, (
        f"hostbox: hostbox did not make {STRAYS[stray]}: move it away, then run "
        "this again; nothing is changed\n"
    ))  # fmt: skip
    assert path.read_text() == "the owner's\n"


@pytest.mark.parametrize("how", PURGES)
def test_a_wrong_name_says_the_one_to_give_and_exits_1(purge, how):
    assert purge(how, "other") == (1, (
        "hostbox: --purge deletes every disk, so it needs the host's name: run it "
        "again with --confirm host; nothing is changed\n"
    ))  # fmt: skip


@pytest.mark.parametrize("how", PURGES)
def test_no_install_id_names_what_removes_the_rest_and_exits_1(purge, machine, how):
    (machine.root / ID).rename(machine.root / "id")
    assert purge(how) == (1, (
        "hostbox: no install id here, so nothing says which Docker objects are this "
        "install's: hostbox host uninstall without --purge removes the rest and "
        "keeps the data; nothing is removed\n"
    ))  # fmt: skip
    assert main(["host", "uninstall"]) == 0
    assert (machine.root / "var/lib/hostbox/hostbox.sqlite3").is_file()
    assert not lexists(machine.root / "usr/local/bin/hostbox")


@pytest.mark.parametrize("how", PURGES)
def test_a_refusal_still_clears_the_copy_a_killed_run_left(purge, machine, how):
    """The copies a killed run left go at the start of every uninstall, the spec
    says, and only those: a refusal changes nothing else."""
    left = machine.root / f"opt/.hostbox-release.{'0' * 32}"
    left.mkdir(mode=0o700, parents=True)
    assert purge(how, "other")[0] == 1
    assert not lexists(left)


def test_a_mount_beneath_a_held_pool_is_named_escaped(box, monkeypatch):
    monkeypatch.setattr(disk, "pool_mounted", lambda _: True)
    monkeypatch.setattr(disk, "mounts", lambda _: {"", "x\nhostbox is removed."})
    with pytest.raises(Refused) as refused:
        disk.unmount_pool(box, "nothing is removed")
    assert "\n" not in str(refused.value)
    assert "/var/lib/hostbox/x\\nhostbox is removed." in str(refused.value)


def test_a_purge_where_hostbox_is_not_installed_claims_only_that_nothing_is_removed(
    box,
):
    """It may have mounted a pool it found to look for an install."""
    with pytest.raises(Refused, match="not installed here, so nothing is removed$"):
        host.uninstall(box, lambda: None, "host", True, "host")
    with pytest.raises(Refused, match="not installed here, so nothing is changed$"):
        host.uninstall(box, lambda: None, "host", False, None)


@pytest.mark.parametrize("how", PURGES)
def test_any_refusal_reaches_the_terminal_with_no_control_character(
    purge, monkeypatch, how
):
    """Whatever a refusal quotes (a mount's source, a file's name), the command
    prints it on its one line, with no escape sequence the terminal would run."""
    def stacked(_):
        raise host.Refused("two filesystems: upper\x1b[2J\nhostbox is removed.")

    monkeypatch.setattr(host, "check_stack", stacked)
    code, said = purge(how)
    assert code == 1 and said.count("\n") == 1 and "\x1b" not in said


def test_made_by_with_no_database_names_it_on_one_line(tmp_path, monkeypatch, capsys):
    data = tmp_path / "missing\x1b[0m\nhostbox is removed."
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(data))
    monkeypatch.setattr(cli, "as_root", lambda: None, raising=False)
    from hostbox.cli import parser

    monkeypatch.setattr(parser, "MAC", False)
    assert main(["host", "made-by", "docker"]) == 1
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "\x1b" not in said, said
