"""Buffer command output and pace the producer while a reader is active."""

import asyncio
from dataclasses import replace

from hostbox.runtime import base

OUTPUT_CAP = 2**20
KILLED_ROOM = 16 * OUTPUT_CAP


class HeldOutput:
    ended: asyncio.Task[base.ExitStatus]

    def __init__(self) -> None:
        self.chunks = asyncio.Queue()
        self.held = {"stdout": 0, "stderr": 0}
        self.cut = set()
        self.reading, self.read = False, asyncio.Event()
        self.released = False

    @property
    def paced(self) -> bool:
        return self.reading and not self.released

    def release(self) -> None:
        """Stops pacing a finished command: the engine will not wait for a reader."""
        self.released = True
        self.read.set()

    async def hold(self, stream: str, data: bytes) -> None:
        while self.paced and 0 < self.held[stream] > OUTPUT_CAP - len(data):
            self.read.clear()
            await self.read.wait()
        cap = KILLED_ROOM if self.reading else OUTPUT_CAP
        room = 0 if stream in self.cut else max(cap - self.held[stream], 0)
        room = len(data) if self.paced else room
        if len(data) > room:
            self.cut.add(stream)
        if room:
            self.held[stream] += min(room, len(data))
            self.chunks.put_nowait((stream, data[:room]))

    async def output(self):
        self.reading = True
        while (chunk := await self.chunks.get()) is not None:
            self.held[chunk[0]] -= len(chunk[1])
            self.read.set()
            yield chunk

    async def wait(self) -> base.ExitStatus:
        status = await asyncio.shield(self.ended)
        while self.reading and any(self.held.values()):
            self.read.clear()
            await self.read.wait()
        return replace(status, truncated=bool(self.cut))
