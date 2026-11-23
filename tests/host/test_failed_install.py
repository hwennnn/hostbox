import shlex
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, READ_ONLY, Machine, release_at, unmount
from test_upgrade import packed

from hostbox import durable
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.own import database_id

PLAIN = replace(FACTS, quota_mount=False, data_mounted=False)
# The user's rows stay with every uninstall, and what the pool held goes with it.
STAYS = ("etc/subuid", "etc/subgid", "inside-the-pool")
EVERY_HOST = (
    "etc/systemd/system", "etc/sysctl.d", "opt", "var/lib", "usr/local/bin",
    "proc/self",
)  # fmt: skip


class Killed(BaseException):
    pass


def changes(argv) -> bool:
    said = " ".join(map(str, argv))
    asked = "is-active" in said or said.startswith("systemctl show ")
    return not (asked or any(said.startswith(row) for row in READ_ONLY))


def failing(machine, n, error):
    """Runs the install's commands, and fails its nth command that changes the host."""
    count = iter(range(n, -1, -1))

    def run(argv):
        if changes(argv) and next(count) == 0:
            raise error(f"stopped at {' '.join(map(str, argv))}")
        return machine(argv)

    return run


def left(root) -> set[str]:
    found = {str(path.relative_to(root)) for path in root.rglob("*")}
    there = {str(p) for f in EVERY_HOST for p in (Path(f), *Path(f).parents)}
    return {path for path in found if not path.startswith(STAYS)} - there


def boundaries(tmp_path) -> int:
    machine = Machine(tmp_path / "clean")
    machine.root.mkdir()
    box = Box(root=machine.root, run=machine, ready=lambda: None, gid=machine.gid)
    host.install(box, release_at(tmp_path / "counted"), PLAIN)
    return len([call for call in machine.calls if changes(call)])


def a_host(tmp_path, n):
    machine = Machine(tmp_path / str(n))
    for folder in EVERY_HOST:
        (machine.root / folder).mkdir(parents=True)
    return machine, Box(root=machine.root, run=machine, ready=lambda: None)


def test_a_first_install_that_fails_names_the_command_that_removes_it(
    tmp_path, monkeypatch, capsys
):
    """At every step it either removed what it made, or its last line is a command,
    with a hostbox that is there, that leaves the host as it was."""
    tarball, digest = packed(release_at(tmp_path / "release"))
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: PLAIN)
    for n in range(boundaries(tmp_path)):
        machine, box = a_host(tmp_path, n)
        broken = replace(box, run=failing(machine, n, Failed), gid=machine.gid)
        monkeypatch.setattr("hostbox.cli.host.target", lambda b=broken: b)
        capsys.readouterr()
        assert main(["host", "install", "--from", str(tarball), "--sha256", digest])
        last = capsys.readouterr().err.splitlines()[-1]
        if "removed what it made" not in last:
            assert last.startswith("To remove what it made: sudo /"), (n, last)
            words = shlex.split(last.partition("sudo ")[2])
            assert (machine.root / words[0].lstrip("/")).is_file(), (n, last)
            assert words[1:5] == ["host", "uninstall", "--purge", "--confirm"]
            box = replace(box, gid=machine.gid)
            host.uninstall(box, lambda: None, words[5], True, words[5])
        assert left(machine.root) == set(), (n, last)


def test_a_first_install_killed_at_any_step_is_removed_by_a_purge(tmp_path):
    for n in range(boundaries(tmp_path)):
        machine, box = a_host(tmp_path, n)
        killed = replace(box, run=failing(machine, n, Killed), gid=machine.gid)
        with pytest.raises(Killed):
            host.install(killed, release_at(tmp_path / f"release-{n}"), PLAIN)
        host.uninstall(replace(box, gid=machine.gid), lambda: None, "h", True, "h")
        assert left(machine.root) == set(), n


def test_a_rerun_over_a_failed_install_finishes_it(tmp_path):
    release = release_at(tmp_path / "release")
    machine, box = a_host(tmp_path, "rerun")
    box = replace(box, gid=machine.gid)
    with pytest.raises(Failed, match="useradd"):
        host.install(replace(box, run=failing(machine, 7, Failed)), release, PLAIN)
    made = (machine.root / "etc/hostbox/install_id").read_text()
    assert (machine.root / "var/lib/hostbox-pool.img").is_file()
    done = host.install(box, release, FACTS)
    assert f"{done.install_id}\n" == made and machine.running


WRITES = (
    *((Path, name) for name in ("mkdir", "touch", "rename", "replace", "write_bytes")),
    *((shutil, name) for name in ("copytree", "copy")),
    *((durable, name) for name in ("sync", "syncfs", "write")),
)


def full_disk(monkeypatch, n, error) -> list[int]:
    """Fails the nth write to the disk the unpack makes, as a full disk does."""
    count = [0]

    def wrapped(write):
        def run(*args, **kwargs):
            count[0] += 1
            if count[0] == n:
                raise error(28, "No space left on device")
            return write(*args, **kwargs)

        return run

    def unpack(*args, real=host.unpack):
        with pytest.MonkeyPatch.context() as inside:
            for owner, name in WRITES:
                inside.setattr(owner, name, wrapped(getattr(owner, name)))
            return real(*args)

    monkeypatch.setattr(host, "unpack", unpack)
    return count


def test_a_full_disk_or_a_kill_at_each_write_of_the_unpack(tmp_path, monkeypatch):
    """What is left is what a rerun finishes and a purge removes, and the run says it
    removed what it made only when nothing of it is left."""
    for error in (OSError, Killed):
        n = 0
        while True:
            n += 1
            machine, box = a_host(tmp_path, f"{error.__name__}-{n}")
            box = replace(box, gid=machine.gid)
            release = release_at(tmp_path / f"r-{error.__name__}-{n}")
            with monkeypatch.context() as patched:
                count = full_disk(patched, n, error)
                try:
                    host.install(box, release, PLAIN)
                except (OSError, Killed):
                    pass
            if count[0] < n:
                break
            said = host.part_way(box, "h")[-1] if error is OSError else ""
            twin = tmp_path / f"twin-{error.__name__}-{n}"
            shutil.copytree(machine.root, twin, symlinks=True)
            if "removed" not in said:
                host.uninstall(box, lambda: None, "h", True, "h")
            assert left(machine.root) == set(), (error, n)
            again = Machine(twin)
            box = Box(root=twin, run=again, ready=lambda: None, gid=again.gid)
            assert host.install(box, release, FACTS) and again.running, (error, n)
        assert n > 8


def a_kept_pool(tmp_path):
    """A pool an uninstall kept, unmounted, on a host with no install id."""
    release = release_at(tmp_path / "release")
    machine, box = a_host(tmp_path, "kept")
    box = replace(box, gid=machine.gid)
    kept = host.install(box, release, PLAIN).install_id
    host.uninstall(box, lambda: None, "h")
    unmount(machine.root)
    (machine.root / "etc/hostbox/install_id").unlink()

    def mounted_then_stopped(argv):
        said = machine(argv)
        if tuple(argv) == ("systemctl", "enable", "--now", "hostbox-pool.service"):
            raise Failed("stopped after the mount")
        return said

    with pytest.raises(Failed, match="after the mount"):
        host.install(replace(box, run=mounted_then_stopped), release, PLAIN)
    return machine, box, release, kept


@pytest.mark.parametrize("unmounted_again", [False, True])
def test_a_rerun_after_a_stop_after_mounting_a_kept_pool_takes_its_id(
    tmp_path, unmounted_again
):
    machine, box, release, kept = a_kept_pool(tmp_path)
    assert host.part_way(box, "h")[-1].endswith("host uninstall"), "keeps the data"
    if unmounted_again:
        unmount(machine.root)
    facts = PLAIN if unmounted_again else FACTS
    assert host.install(box, release, facts).install_id == kept
    recorded = (machine.root / "etc/hostbox/install_id").read_text()
    data = database_id(machine.root / "var/lib/hostbox/hostbox.sqlite3")
    assert (recorded, data) == (f"{kept}\n", kept)


def test_a_purge_after_a_stop_after_mounting_a_kept_pool(tmp_path):
    machine, box, _, _ = a_kept_pool(tmp_path)
    host.uninstall(box, lambda: None, "h")
    assert (machine.root / "var/lib/hostbox-pool.img").is_file()
    host.uninstall(box, lambda: None, "h", True, "h")
    assert left(machine.root) == set()


def test_ctrl_c_in_a_first_install_says_the_same_last_lines(
    tmp_path, monkeypatch, capsys
):
    tarball, digest = packed(release_at(tmp_path / "release"))
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: PLAIN)
    machine, box = a_host(tmp_path, "ctrl-c")
    ctrl_c = failing(machine, 7, lambda _: KeyboardInterrupt())
    broken = replace(box, run=ctrl_c, gid=machine.gid)
    monkeypatch.setattr("hostbox.cli.host.target", lambda: broken)
    assert main(["host", "install", "--from", str(tarball), "--sha256", digest]) == 130
    said = capsys.readouterr().err.splitlines()
    assert said[0] == "hostbox: interrupted"
    assert said[-1].startswith("To remove what it made: sudo /opt/hostbox/0.1.0/")


def stopped_early(tmp_path, name):
    """A first install stopped at its first command, so only its id is there."""
    machine, box = a_host(tmp_path, name)
    box = replace(box, gid=machine.gid)
    with pytest.raises(Killed):
        early = replace(box, run=failing(machine, 0, Killed))
        host.install(early, release_at(tmp_path / "release"), PLAIN)
    return machine, box, (machine.root / "etc/hostbox/install_id").read_text().strip()


def test_a_link_at_the_name_a_version_is_made_under_is_never_followed(tmp_path):
    machine, box, made = stopped_early(tmp_path, "link")
    theirs = tmp_path / "theirs"
    (theirs / "0.1.0/lib").mkdir(parents=True)
    (theirs / "0.1.0/lib/precious").write_text("kept")
    shutil.rmtree(machine.root / "opt/hostbox", ignore_errors=True)
    (machine.root / f"opt/.hostbox.{made}").symlink_to(theirs)
    with pytest.raises(Exception, match="did not make"):
        host.install(box, release_at(tmp_path / "again"), FACTS)
    assert (theirs / "0.1.0/lib/precious").read_text() == "kept"
    assert not (machine.root / "opt/hostbox").is_symlink()


def test_a_folder_that_only_ends_in_the_id_is_not_this_installs(tmp_path):
    machine, box, made = stopped_early(tmp_path, "named")
    theirs = machine.root / f"opt/hostbox/.customer-backup.{made}"
    theirs.mkdir(parents=True)
    (theirs / "precious").write_text("kept")
    with pytest.raises(Exception, match="did not make"):
        host.uninstall(box, lambda: None, "h", True, "h")
    assert (theirs / "precious").read_text() == "kept"
