"""Create, mount and remove the host's guest storage pool."""

import os
from dataclasses import replace
from pathlib import PurePosixPath

from hostbox.host.box import NEW_FILE, Box, Failed, read, temporary
from hostbox.host.own import (
    DATA,
    MOUNTS,
    POOL_IMAGE,
    POOL_UNIT,
    mounted,
    mounts,
    pool_mounted,
    printed,
    remove,
    write,
)
from hostbox.host.plan import Pool, Refused, pool_image_gib
from hostbox.host.probe import HostFacts, limits_disks
from hostbox.host.units import MARK

POOL_SERVICE = "hostbox-pool.service"
FRESH = str(temporary(PurePosixPath(POOL_IMAGE)))
UNIT = f"""\
{MARK}[Unit]
Description=hostbox disk pool
RequiresMountsFor=/var/lib
Before=hostboxd.service
ConditionPathIsMountPoint=!{DATA}

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'mount -o prjquota,nosuid,nodev \
"$(losetup --direct-io=on -f --show {POOL_IMAGE})" {DATA}'
ExecStop=umount -d {DATA}

[Install]
RequiredBy=hostboxd.service
"""


def unit(vm: bool) -> str:
    """The jailer makes /dev/kvm and /dev/net/tun in each jail, on the pool."""
    return UNIT.replace(",nodev", "") if vm else UNIT


def pool_unit(box: Box, vm: bool = False) -> dict[str, str]:
    return {POOL_UNIT: unit(vm)} if box.at(POOL_UNIT).exists() else {}


def owned_pool(box: Box) -> bool:
    return bool(pool_unit(box)) and box.at(POOL_IMAGE).is_file()


def pool_room(box: Box, facts: HostFacts) -> HostFacts:
    """hostbox's pool, mounted or not, keeps the size it was made with."""
    left = box.at(FRESH)
    if owned_pool(box):
        return replace(facts, pool_gib=box.at(POOL_IMAGE).stat().st_size // 2**30)
    if left.is_file() and not facts.data_mounted:
        # The decision counts the image's whole GiB, so the MiB said with it do too.
        size, mib = left.stat().st_size // 2**30, facts.disk_free_mib
        free = facts.disk_free_gib + size
        mib = None if mib is None else mib + size * 1024
        return replace(facts, disk_free_gib=free, disk_free_mib=mib)
    return facts


def make_pool(box: Box, facts: HostFacts, pool: Pool, vm: bool = False) -> HostFacts:
    data = box.at(DATA)
    if owned_pool(box):
        return mount_pool(box, facts, vm)
    if facts.data_mounted or (data.is_dir() and any(data.iterdir())):
        return facts
    write(box, POOL_UNIT, unit(vm))
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    fresh = box.at(FRESH)
    remove(box, FRESH)
    os.close(os.open(fresh, NEW_FILE, 0o600))
    size = facts.pool_choice or pool_image_gib(pool.disk_budget_gib)
    box.run(("fallocate", "-l", f"{size}G", str(fresh)))
    box.run(("mkfs.xfs", "-q", str(fresh)))
    fresh.replace(box.at(POOL_IMAGE))
    return mount_pool(box, facts, vm)


def mount_pool(box: Box, facts: HostFacts, vm: bool = False) -> HostFacts:
    """Every run mounts hostbox's pool, and checks it, before it renders a file."""
    if not owned_pool(box):
        return facts
    if facts.quota_mount:
        remount(box, vm)
        return facts
    data = box.at(DATA)
    if facts.data_mounted:
        raise Refused(f"{DATA} has a mount with no disk limit over hostbox's pool")
    if data.is_dir() and any(data.iterdir()):
        raise Refused(
            f"hostbox's pool is not mounted, and it would hide what {DATA} holds"
        )
    write(box, POOL_UNIT, unit(vm))
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    box.run(("systemctl", "daemon-reload"))
    box.run(("systemctl", "enable", "--now", POOL_SERVICE))
    if not limits_disks(read(box, MOUNTS)):
        raise Failed(f"{POOL_SERVICE} left {DATA} without an XFS prjquota mount")
    return replace(facts, quota_mount=True, data_mounted=True)


def nodev(box: Box) -> bool:
    mounts = [line.split(" - ")[0].split() for line in read(box, MOUNTS).splitlines()]
    here = [fields[5].split(",") for fields in mounts if fields[4] == DATA]
    return bool(here) and "nodev" in here[-1]


def remount(box: Box, vm: bool) -> None:
    """A run that changes the runtime changes the mounted pool's options to match."""
    if nodev(box) != vm:
        return
    flag = "remount,dev" if vm else "remount,nodev"
    needs = f"hostbox's pool at {DATA} needs {flag}"
    try:
        box.run(("mount", "-o", flag, str(box.at(DATA))))
    except Failed as why:
        raise Refused(f"{needs}, and {flag} failed: {why}") from why
    if nodev(box) == vm:
        raise Refused(f"{needs}, and it did not take")


def mount_to_purge(box: Box) -> None:
    """A purge reads what the install made from its records on the pool, so a pool
    that is not mounted, as after an uninstall and a reboot, is mounted first."""
    if not owned_pool(box) or mounted(box):
        return
    data = box.at(DATA)
    if not (data.is_dir() and any(data.iterdir())):
        box.run(("systemctl", "enable", "--now", POOL_SERVICE))
    if not mounted(box):
        raise Refused(
            f"hostbox's pool is not mounted at {DATA}, and the records of what this "
            f"install made are on it: sudo systemctl restart {POOL_SERVICE}, then "
            "run this again; nothing is removed"
        )


def unmount_pool(box: Box, then: str) -> None:
    """The unit's `umount -d` fails on a pool something holds, and systemctl says
    nothing of it, so the unmount is tried once more and a pool still mounted stops."""
    if not pool_mounted(box):
        return
    box.asks("umount", "-d", str(box.at(DATA)))
    box.asks("systemctl", "reset-failed", POOL_SERVICE)
    if pool_mounted(box):
        under = sorted(printed(f"{DATA}/{at}") for at in mounts(box) - {""})
        beneath = ", ".join(under)
        held = f"a mount beneath it holds it, {beneath}" if beneath else (
            f"something holds it open, which sudo fuser -vm {DATA} names"
        )
        raise Refused(f"hostbox's pool at {DATA} does not unmount: {held}; {then}")


def try_unmount(box: Box) -> None:
    """Before a purge removes anything: the pool must unmount at its end."""
    if not (owned_pool(box) and pool_mounted(box)):
        return
    box.run(("systemctl", "stop", POOL_SERVICE))
    said = "stop it, then run this again; hostboxd is stopped, and nothing is removed"
    unmount_pool(box, said)
    box.run(("systemctl", "start", POOL_SERVICE))
    if not pool_mounted(box):
        raise Refused(
            f"{POOL_SERVICE} did not mount the pool again: sudo systemctl restart "
            f"{POOL_SERVICE}, then run this again; nothing is removed"
        )


def remove_pool(box: Box) -> None:
    if box.at(POOL_UNIT).exists():
        box.run(("systemctl", "disable", "--now", POOL_SERVICE))
    unmount_pool(box, (
        "its image and the records on it stay, with its unit and /etc/hostbox: once "
        "nothing holds it, run the purge again, sudo sh install.sh --from RELEASE "
        "--purge, with the release that was installed"
    ))  # fmt: skip
    remove(box, POOL_IMAGE)
    remove(box, POOL_UNIT)
