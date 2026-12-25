from dataclasses import replace

import pytest
from install_fakes import FACTS

from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.runtime import microvm_net as net

ROOT = "25 1 254:1 / / rw,relatime shared:1 - ext4 /dev/vda1 rw\n"
RUN = "26 25 0:23 / /run rw,nosuid,nodev shared:5 - tmpfs tmpfs rw,mode=755\n"
BOUND = "612 26 0:23 /netns /run/netns rw,nosuid,nodev shared:350 - tmpfs tmpfs rw\n"
ELSEWHERE = "612 26 0:23 /elsewhere /run/netns rw shared:350 - tmpfs tmpfs rw\n"
OWN_TMPFS = "612 26 0:61 / /run/netns rw shared:350 - tmpfs tmpfs rw\n"
NAMED = "613 612 0:4 net:[4026532281] /run/netns/x rw shared:351 - nsfs nsfs rw\n"
UMOUNT = ("umount", "/run/netns")
BOOT, RECORD = "3f1e0d4c-0000-4000-8000-000000000001", "var/lib/hostbox/netns-mount"


@pytest.mark.parametrize(
    ("mounts", "bound"),
    [
        (ROOT + RUN + BOUND, True),
        (ROOT + RUN + BOUND + NAMED, True),
        (ROOT + RUN, False),
        (ROOT + RUN + ELSEWHERE, False),
        (ROOT + RUN + OWN_TMPFS, False),
        (ROOT + RUN + BOUND + BOUND.replace("612 26", "614 612"), False),
    ],
)
def test_only_the_bind_ip_netns_makes_of_the_folder_on_itself_is_it(mounts, bound):
    assert net.self_bound(mounts) is bound


def at_uninstall(box, machine, release, mounts, marked=BOOT, names=(), busy=False):
    host.install(box, release, FACTS)
    info = machine.root / "proc/self/mountinfo"
    info.parent.mkdir(parents=True, exist_ok=True)
    info.write_text((info.read_text() if info.exists() else "") + mounts)
    folder = machine.root / "run/netns"
    folder.mkdir(parents=True)
    for name in names:
        (folder / name).touch()
    boot_id = machine.root / "proc/sys/kernel/random/boot_id"
    boot_id.parent.mkdir(parents=True)
    boot_id.write_text(f"{BOOT}\n")
    if marked:
        (machine.root / RECORD).write_text(f"{marked}\n")

    def run(argv):
        if tuple(argv) == UMOUNT and busy:
            machine.calls.append(UMOUNT)
            raise Failed("umount: /run/netns: target is busy.")
        return machine(argv)

    machine.calls = []
    return replace(box, run=run)


@pytest.mark.parametrize("purge", [False, True])
def test_uninstall_unmounts_the_netns_bind_hostbox_made_once_it_is_empty(
    box, machine, release, capsys, purge
):
    box = at_uninstall(box, machine, release, ROOT + RUN + BOUND)
    host.uninstall(box, lambda: None, "host", purge, "host")
    assert machine.calls.count(UMOUNT) == 1
    assert "netns" not in capsys.readouterr().out
    assert not (machine.root / RECORD).exists()


@pytest.mark.parametrize(
    ("mounts", "marked", "names"),
    [
        (ROOT + RUN + BOUND, None, ()),
        (ROOT + RUN + BOUND, BOOT.replace("1", "2"), ()),
        (ROOT + RUN + BOUND + NAMED, BOOT, ("x",)),
        (ROOT + RUN + OWN_TMPFS, BOOT, ()),
        (ROOT + RUN, BOOT, ()),
    ],
)
def test_uninstall_leaves_a_netns_mount_it_cannot_call_its_own(
    box, machine, release, capsys, mounts, marked, names
):
    box = at_uninstall(box, machine, release, mounts, marked, names)
    host.uninstall(box, lambda: None, "host", True, "host")
    assert UMOUNT not in machine.calls
    assert "netns" not in capsys.readouterr().out


def test_a_plain_uninstall_keeps_the_record_while_a_name_keeps_the_mount(
    box, machine, release
):
    box = at_uninstall(box, machine, release, ROOT + RUN + BOUND + NAMED, names="x")
    host.uninstall(box, lambda: None, "host")
    assert UMOUNT not in machine.calls and (machine.root / RECORD).exists()


def test_a_busy_netns_mount_is_one_line_and_the_purge_goes_on(
    box, machine, release, capsys
):
    box = at_uninstall(box, machine, release, ROOT + RUN + BOUND, busy=True)
    host.uninstall(box, lambda: None, "host", True, "host")
    (line,) = [s for s in capsys.readouterr().out.splitlines() if "netns" in s]
    assert "target is busy" in line and "reboot" in line
    assert not (machine.root / "var/lib/hostbox").exists()
