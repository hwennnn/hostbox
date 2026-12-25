import asyncio
import errno
import os
import sqlite3
import subprocess

import pytest

from hostbox.host.plan import pool_image_gib
from hostbox.runtime.disk_pool import DiskPool

BUDGET_GIB = 2
pytestmark = [
    pytest.mark.isolation,
    pytest.mark.skipif(os.geteuid() != 0, reason="needs root to mount an XFS image"),
]


@pytest.fixture
def pool(tmp_path):
    image, root = tmp_path / "pool.img", tmp_path / "pool"
    size = f"{pool_image_gib(BUDGET_GIB)}G"
    subprocess.run(["fallocate", "-l", size, str(image)], check=True)
    subprocess.run(["mkfs.xfs", "-q", str(image)], check=True)
    root.mkdir()
    mount = ["mount", "-o", "loop,prjquota,nosuid,nodev", str(image), str(root)]
    subprocess.run(mount, check=True)
    try:
        yield DiskPool(root)
    finally:
        subprocess.run(["umount", "-d", str(root)], check=True)
        image.unlink()


def fill(folder) -> int:
    """XFS answers a full project quota with ENOSPC, as it does a full filesystem."""
    chunk, written = bytes(2**20), 0
    fd = os.open(folder / "fill", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        while True:
            written += os.write(fd, chunk)
    except OSError as stopped:
        assert stopped.errno == errno.ENOSPC
        return written
    finally:
        os.close(fd)


def test_a_guest_filling_its_quota_leaves_the_neighbour_and_the_database_writable(
    pool,
):
    quota = BUDGET_GIB // 2
    for project, name in enumerate(("m_full", "m_next"), start=1):
        asyncio.run(pool.make(name, project, quota))
    assert fill(pool.folder("m_full")) == quota * 2**30
    assert fill(pool.folder("m_next")) == quota * 2**30
    database = sqlite3.connect(pool.root / "hostbox.sqlite3")
    database.execute("CREATE TABLE events (body BLOB)")
    with database:
        database.executemany(
            "INSERT INTO events VALUES (?)", ((bytes(2**20),) for _ in range(256))
        )
    database.close()
