import stat
import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, tree, unmount
from test_upgrade import packed

from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.plan import POOL_RESERVE_GIB, Refused, pool_image_gib
from hostbox.host.units import MARK

PLAIN = replace(FACTS, quota_mount=False, data_mounted=False)
UNIT = "etc/systemd/system/hostbox-pool.service"
ENABLE = ("systemctl", "enable", "--now", "hostbox-pool.service")
IMAGE = "var/lib/hostbox-pool.img"


def made_pool(machine):
    return [call for call in machine.calls if call[0] in ("fallocate", "mkfs.xfs")]


def test_a_plain_host_gets_a_fixed_xfs_pool_and_the_disk_limit(box, machine, release):
    done = host.install(box, release, PLAIN)
    root = machine.root
    budget = tomllib.loads((root / "etc/hostbox/config.toml").read_text())
    image = str(root / "var/lib/.hostbox-pool.img.new")
    assert made_pool(machine) == [
        (
            "fallocate",
            "-l",
            f"{pool_image_gib(budget['limits']['disk_budget_gib'])}G",
            image,
        ),
        ("mkfs.xfs", "-q", image),
    ]
    assert stat.S_IMODE((root / IMAGE).stat().st_mode) == 0o600
    unit = (root / UNIT).read_text()
    assert unit.startswith(MARK)
    assert "losetup --direct-io=on -f --show /var/lib/hostbox-pool.img" in unit
    assert "mount -o prjquota,nosuid,nodev" in unit
    assert "RequiredBy=hostboxd.service" in unit
    enable = ("systemctl", "enable", "--now", "hostbox-pool.service")
    assert machine.calls.index(enable) < machine.calls.index(
        ("systemctl", "enable", "--now", "hostboxd")
    )
    assert budget["disk_pool"] == "/var/lib/hostbox"
    assert "disk hold" in done.statement


@pytest.mark.parametrize("qualifies", [True, False])
def test_a_mount_already_there_is_left_alone(box, machine, release, qualifies):
    host.install(box, release, replace(PLAIN, data_mounted=True, quota_mount=qualifies))
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert made_pool(machine) == []
    assert not (machine.root / UNIT).exists()
    assert ("disk_pool" in config) is qualifies


def test_data_already_in_the_folder_is_never_hidden(box, machine, release):
    host.install(box, release, replace(PLAIN, data_mounted=True))
    machine.calls = []
    host.install(box, release, PLAIN)
    assert made_pool(machine) == []
    assert not (machine.root / UNIT).exists()


def test_a_rerun_on_the_pool_changes_nothing(box, machine, release):
    host.install(box, release, PLAIN)
    before, machine.calls = tree(machine.root), []
    host.install(box, release, FACTS)
    assert tree(machine.root) == before
    assert machine.changing() == []


def rerun(box, release, _):
    host.install(box, release, FACTS)


def upgrade(box, _, tmp_path):
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS)


def resize(box, *_):
    host.resize(box, replace(FACTS, mem_available_mib=6000), lambda old, new: True)


@pytest.mark.parametrize("run", [rerun, upgrade, resize])
def test_a_changed_pool_unit_on_a_mounted_pool_is_repaired(
    box, machine, release, tmp_path, run
):
    host.install(box, release, PLAIN)
    unit = machine.root / UNIT
    good = unit.read_text()
    unit.write_text(MARK + "[Service]\nExecStart=/bin/false\n")
    machine.calls = []
    run(box, release, tmp_path)
    assert unit.read_text() == good
    starts = [c for c in machine.calls if c[-1] == "hostboxd" and "is-active" not in c]
    reload = machine.calls.index(("systemctl", "daemon-reload"))
    assert reload < machine.calls.index(starts[-1])
    assert made_pool(machine) == []
    assert not (machine.root / "var/lib/hostbox/applying.json").exists()


def rerun_unmounted(box, release, _, facts=PLAIN):
    host.install(box, release, facts)


def upgrade_unmounted(box, _, tmp_path, facts=PLAIN):
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, facts)


def resize_unmounted(box, *_, facts=PLAIN):
    host.resize(box, replace(facts, mem_available_mib=6000), lambda old, new: True)


UNMOUNTED = [rerun_unmounted, upgrade_unmounted, resize_unmounted]


@pytest.mark.parametrize("run", UNMOUNTED)
def test_a_pool_that_is_not_mounted_is_mounted_before_any_config(
    box, machine, release, tmp_path, run
):
    host.install(box, release, PLAIN)
    unmount(machine.root)
    unit, config = machine.root / UNIT, machine.root / "etc/hostbox/config.toml"
    good, before = unit.read_text(), config.read_text()
    unit.write_text(MARK + "[Service]\nExecStart=/bin/false\n")
    machine.calls, seen = [], []

    def watched(argv):
        if tuple(map(str, argv)) == ENABLE:
            seen.append((unit.read_text(), config.read_text()))
        return machine(argv)

    run(replace(box, run=watched), release, tmp_path)
    assert seen == [(good, before)]
    assert machine.calls.index(("systemctl", "daemon-reload")) < machine.calls.index(
        ENABLE
    )
    assert tomllib.loads(config.read_text())["disk_pool"] == "/var/lib/hostbox"
    assert made_pool(machine) == []


def files_in_the_folder(root):
    unmount(root)
    data = root / "var/lib/hostbox"
    database = "hostbox.sqlite3"
    (data / database).write_bytes((root / "inside-the-pool" / database).read_bytes())
    return PLAIN


def another_mount(root):
    unmount(root)
    return replace(PLAIN, data_mounted=True)


@pytest.mark.parametrize("left", [files_in_the_folder, another_mount])
@pytest.mark.parametrize("run", UNMOUNTED)
def test_a_pool_that_cannot_be_mounted_is_refused_before_any_change(
    box, machine, release, tmp_path, run, left
):
    host.install(box, release, PLAIN)
    facts, config = left(machine.root), machine.root / "etc/hostbox/config.toml"
    before, machine.calls = config.read_text(), []
    with pytest.raises(Refused, match="/var/lib/hostbox"):
        run(box, release, tmp_path, facts=facts)
    assert config.read_text() == before
    assert machine.changing() == []


@pytest.mark.parametrize("first", [True, False])
def test_a_pool_that_mounts_without_quotas_stops_before_any_config(
    box, machine, release, first
):
    if not first:
        host.install(box, release, PLAIN)
        unmount(machine.root)
    config = machine.root / "etc/hostbox/config.toml"
    before = config.read_text() if config.exists() else None

    def no_quotas(argv):
        said = machine(argv)
        if tuple(map(str, argv)) == ENABLE:
            (machine.root / "proc/self/mountinfo").write_text("")
        return said

    with pytest.raises(Failed, match="prjquota"):
        if first:
            host.install(replace(box, run=no_quotas), release, PLAIN)
        else:
            resize_unmounted(replace(box, run=no_quotas))
    assert (config.read_text() if config.exists() else None) == before


def test_an_image_hostbox_did_not_make_is_refused_before_any_change(
    box, machine, release
):
    (machine.root / "var/lib").mkdir(parents=True)
    (machine.root / IMAGE).write_text("theirs")
    with pytest.raises(Refused, match="hostbox-pool.img"):
        host.install(box, release, PLAIN)
    assert machine.changing() == []


def test_uninstall_keeps_the_pool_and_purge_removes_it(box, machine, release):
    host.install(box, release, PLAIN)
    host.uninstall(box, lambda: None, "host")
    assert (machine.root / UNIT).is_file() and (machine.root / IMAGE).is_file()
    host.install(box, release, FACTS)
    machine.calls = []
    host.uninstall(box, lambda: None, "host", True, "host")
    assert ("systemctl", "disable", "--now", "hostbox-pool.service") in machine.calls
    assert not (machine.root / UNIT).exists()
    assert not (machine.root / IMAGE).exists()
    assert not (machine.root / "var/lib/hostbox").exists()


def test_a_pool_unit_repair_that_stopped_is_applied_by_the_next_run(
    box, machine, release
):
    host.install(box, release, PLAIN)
    (machine.root / UNIT).write_text(MARK + "[Service]\nExecStart=/bin/false\n")

    def run(argv):
        if argv == ("systemctl", "daemon-reload"):
            raise Failed("stopped")
        return machine(argv)

    with pytest.raises(Failed):
        host.install(replace(box, run=run), release, FACTS)
    machine.calls = []
    assert host.install(box, release, FACTS).changed == ("/" + UNIT,)
    assert ("systemctl", "daemon-reload") in machine.calls
    assert not (machine.root / "var/lib/hostbox/applying.json").exists()


def budget(machine):
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    return config["limits"]["disk_budget_gib"]


def uninstalled(box, release):
    host.install(box, release, replace(PLAIN, disk_free_gib=24))
    host.uninstall(box, lambda: None, "host")


def died_adding_the_user(box, release):
    def run(argv):
        if argv[0] == "useradd":
            raise Failed("killed")
        return box.run(argv)

    with pytest.raises(Failed):
        host.install(replace(box, run=run), release, replace(PLAIN, disk_free_gib=24))


@pytest.mark.parametrize("left", [uninstalled, died_adding_the_user])
def test_an_install_over_a_pool_hostbox_left_takes_it_as_it_is(
    box, machine, release, left
):
    left(box, release)
    host.install(box, release, replace(FACTS, disk_free_gib=11))
    assert budget(machine) == 9
    assert [call[:3] for call in made_pool(machine)][0] == ("fallocate", "-l", "12G")
    assert len(made_pool(machine)) == 2


def stopped_at(box, release, step):
    def run(argv):
        if tuple(map(str, argv[: len(step)])) == step:
            raise Failed("stopped")
        return box.run(argv)

    with pytest.raises(Failed):
        host.install(replace(box, run=run), release, replace(PLAIN, disk_free_gib=24))


def failed_mount(box, release):
    stopped_at(box, release, ("systemctl", "enable", "--now", "hostbox-pool.service"))


def died_making(box, release):
    stopped_at(box, release, ("mkfs.xfs",))


def uninstalled_and_rebooted(box, release):
    uninstalled(box, release)
    unmount(box.root)


@pytest.mark.parametrize("left", [failed_mount, died_making, uninstalled_and_rebooted])
def test_a_retry_on_a_pool_that_is_not_mounted_takes_its_room_back(
    box, machine, release, left
):
    left(box, release)
    machine.calls = []
    host.install(box, release, replace(PLAIN, disk_free_gib=12))
    assert budget(machine) == 9
    assert (machine.root / IMAGE).stat().st_size == 12 * 2**30
    assert ("systemctl", "enable", "--now", "hostbox-pool.service") in machine.calls
    assert len(made_pool(machine)) == (2 if left is died_making else 0)


@pytest.mark.parametrize(
    ("host_free", "facts"),
    [(24, replace(FACTS, disk_free_gib=11)), (240, replace(FACTS, disk_free_gib=119)),
     (24, replace(PLAIN, disk_free_gib=12))],
)  # fmt: skip
def test_a_resize_on_the_pool_keeps_its_size(box, machine, release, host_free, facts):
    host.install(box, release, replace(PLAIN, disk_free_gib=host_free))
    before = budget(machine)
    if not facts.data_mounted:
        unmount(machine.root)
    facts = replace(facts, mem_available_mib=6000)
    assert host.resize(box, facts, lambda old, new: True)
    assert budget(machine) == before


def test_kept_data_on_the_owners_mount_is_taken_back_on_less_room(
    box, machine, release
):
    first = host.install(box, release, replace(FACTS, disk_free_gib=20))
    host.uninstall(box, lambda: None, "host")
    again = host.install(box, release, replace(FACTS, disk_free_gib=11))
    assert again.install_id == first.install_id


def test_an_install_hostbox_left_on_a_pool_that_is_not_mounted_is_a_rerun(
    box, machine, release
):
    uninstalled_and_rebooted(box, release)
    host.install(box, release, replace(PLAIN, disk_free_gib=12, mem_available_mib=900))
    assert ("systemctl", "enable", "--now", "hostbox-pool.service") in machine.calls


def test_the_pool_keeps_room_past_every_disk_it_lets_guests_have(box, machine, release):
    host.install(box, release, replace(PLAIN, disk_free_gib=24))
    image = (machine.root / IMAGE).stat().st_size
    assert (image // 2**30, budget(machine)) == (12, 9)
    xfs_share = image // 50
    assert image - budget(machine) * 2**30 >= POOL_RESERVE_GIB * 2**30 + xfs_share


def test_the_install_output_reads_the_pool_it_made(
    box, machine, release, monkeypatch, capsys
):
    tarball, digest = packed(release)
    monkeypatch.setattr("hostbox.cli.host.target", lambda: box)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: PLAIN)
    monkeypatch.setattr("hostbox.cli.host.self_test", lambda _, **kwargs: None)
    monkeypatch.setattr("hostbox.cli.host.owner", lambda _: "owner")
    monkeypatch.setattr("hostbox.cli.host.address", lambda: "203.0.113.7")
    assert main(["host", "install", "--from", str(tarball), "--sha256", digest]) == 0
    out = capsys.readouterr().out
    assert made_pool(machine) and "disk hold" in out
    assert "disks are not limited" not in out
