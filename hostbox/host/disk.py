import os
from dataclasses import replace
from pathlib import PurePosixPath

from hostbox.host.box import NEW_FILE, Box, Failed, read, temporary
from hostbox.host.own import DATA, POOL_IMAGE, POOL_UNIT, remove, write
from hostbox.host.plan import DISK_LEFT_FREE_GIB, Pool, Refused, pool_image_gib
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


def pool_unit(box: Box) -> dict[str, str]:
    return {POOL_UNIT: UNIT} if box.at(POOL_UNIT).exists() else {}


def owned_pool(box: Box) -> bool:
    return bool(pool_unit(box)) and box.at(POOL_IMAGE).is_file()


def pool_room(box: Box, facts: HostFacts) -> HostFacts:
    """hostbox's pool, mounted or not, keeps the size it was made with."""
    left = box.at(FRESH)
    if owned_pool(box):
        room = box.at(POOL_IMAGE).stat().st_size // 2**30
        free = max(2 * room, room + DISK_LEFT_FREE_GIB)
    elif left.is_file() and not facts.data_mounted:
        free = facts.disk_free_gib + left.stat().st_size // 2**30
    else:
        return facts
    return replace(facts, disk_free_gib=free)


def make_pool(box: Box, facts: HostFacts, pool: Pool) -> HostFacts:
    data = box.at(DATA)
    if owned_pool(box):
        return mount_pool(box, facts)
    if facts.data_mounted or (data.is_dir() and any(data.iterdir())):
        return facts
    write(box, POOL_UNIT, UNIT)
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    fresh = box.at(FRESH)
    remove(box, FRESH)
    os.close(os.open(fresh, NEW_FILE, 0o600))
    box.run(("fallocate", "-l", f"{pool_image_gib(pool.disk_budget_gib)}G", str(fresh)))
    box.run(("mkfs.xfs", "-q", str(fresh)))
    fresh.replace(box.at(POOL_IMAGE))
    return mount_pool(box, facts)


def mount_pool(box: Box, facts: HostFacts) -> HostFacts:
    """Every run mounts hostbox's pool, and checks it, before it renders a file."""
    if not owned_pool(box) or facts.quota_mount:
        return facts
    data = box.at(DATA)
    if facts.data_mounted:
        raise Refused(f"{DATA} has a mount with no disk limit over hostbox's pool")
    if data.is_dir() and any(data.iterdir()):
        raise Refused(
            f"hostbox's pool is not mounted, and it would hide what {DATA} holds"
        )
    write(box, POOL_UNIT, UNIT)
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    box.run(("systemctl", "daemon-reload"))
    box.run(("systemctl", "enable", "--now", POOL_SERVICE))
    if not limits_disks(read(box, "/proc/self/mountinfo")):
        raise Failed(f"{POOL_SERVICE} left {DATA} without an XFS prjquota mount")
    return replace(facts, quota_mount=True, data_mounted=True)


def remove_pool(box: Box) -> None:
    if box.at(POOL_UNIT).exists():
        box.run(("systemctl", "disable", "--now", POOL_SERVICE))
    remove(box, POOL_IMAGE)
    remove(box, POOL_UNIT)
