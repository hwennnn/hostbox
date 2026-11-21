import asyncio
import os
import shutil
from pathlib import Path

from hostbox.runtime.base import RuntimeUnavailable

INODES_PER_GIB = 65_536


def whole_disk(block: Path) -> str:
    return f"/dev/{(block.parent if (block / 'partition').exists() else block).name}"


class DiskPool:
    def __init__(self, root: Path) -> None:
        self.root = root

    def folder(self, machine_id: str) -> Path:
        return self.root / "disks" / machine_id

    def snapshot(self, snapshot_id: str) -> dict[str, str]:
        """A snapshot's folder, made if missing, as options for its bind volumes."""
        folder = self.root / "snapshots" / snapshot_id
        folder.mkdir(parents=True, exist_ok=True)
        return {"type": "none", "o": "bind", "device": str(folder)}

    def device(self) -> str:
        found = os.stat(self.root).st_dev
        sysfs = f"/sys/dev/block/{os.major(found)}:{os.minor(found)}"
        return whole_disk(Path(sysfs).resolve())

    async def make(
        self, machine_id: str, project: int, size_gib: int
    ) -> dict[str, str]:
        folder = self.folder(machine_id)
        folder.mkdir(parents=True, exist_ok=True)
        await self._limit(machine_id, project, size_gib)
        return {"type": "none", "o": "bind", "device": str(folder)}

    async def _limit(self, machine_id: str, project: int, size_gib: int) -> None:
        inodes = size_gib * INODES_PER_GIB
        made = f"project -s -p {self.folder(machine_id)} {project}"
        limit = f"limit -p bhard={size_gib}g ihard={inodes} {project}"
        await self._quota("-c", made, "-c", limit)

    async def _quota(self, *commands: str) -> str:
        argv = ["xfs_quota", "-x", *commands, str(self.root)]
        done = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        report, said = await done.communicate()
        if done.returncode or said:
            raise RuntimeUnavailable(f"xfs_quota: {said[:200]!r}")
        return report.decode()

    async def taken(self) -> dict[int, int]:
        report = await self._quota("-c", "report -p -n -N -b")
        rows = (line.split() for line in report.splitlines() if line.strip())
        return {int(row[0].lstrip("#")): int(row[1]) * 2**10 for row in rows}

    async def remove(self, machine_id: str, kind: str = "disks") -> None:
        folder = self.root / kind / machine_id
        try:
            await asyncio.to_thread(shutil.rmtree, folder)
        except FileNotFoundError as error:
            if folder.exists():
                raise RuntimeUnavailable(f"rmtree: {error!r}") from error
        except OSError as error:
            raise RuntimeUnavailable(f"rmtree: {error!r}") from error
