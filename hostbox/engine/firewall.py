import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

NFT = "nft"
LIST = (NFT, "list", "table", "inet", "hostbox")
CHECK_SECONDS = 2
NFT_SECONDS = 10

Ran = tuple[int, str, str]


async def nft(argv: Sequence[str]) -> Ran:
    try:
        made = await asyncio.create_subprocess_exec(
            *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except OSError as why:
        return 1, "", str(why)
    try:
        out, err = await asyncio.wait_for(made.communicate(), NFT_SECONDS)
    except TimeoutError:
        return 1, "", f"{argv[0]} did not answer in {NFT_SECONDS} seconds"
    finally:
        if made.returncode is None:  # Timed out or cancelled: it must not load later.
            made.kill()
            await made.wait()
    said = err.decode().strip().splitlines()
    return made.returncode or 0, out.decode(), said[0] if said else ""


class Firewall:
    """Loads the installed table again when another tool removes or changes it: a
    restart of nftables.service with `flush ruleset`, a firewall tool's reload, or
    `nft flush ruleset` by hand. The table it wants is nft's listing right after its
    own load, so nft's way of printing a rule never reads as a change."""

    def __init__(
        self, path: Path, run: Callable[[Sequence[str]], Awaitable[Ran]] = nft,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:  # fmt: skip
        self.path, self._run, self._sleep = path, run, sleep
        self.wanted: str | None = None
        self.down: str | None = None

    async def check(self) -> None:
        code, listed, _ = await self._run(LIST)
        if code == 0 and listed == self.wanted:
            self.down = None
            return
        what = "missing" if code else "changed"
        code, _, said = await self._run((NFT, "-f", str(self.path)))
        if code == 0:
            code, listed, said = await self._run(LIST)
        if code == 0 and self.wanted not in (None, listed):
            # Removed again between the load and the listing: never the table to want.
            code, said = 1, "another tool changed it again at once"
        if code:
            down = f"the firewall table inet hostbox is {what}, and loading "
            down += f"{self.path} failed: {said}"
            if self.down is None:
                logging.error("%s", down)
            self.down = down
            return
        if self.wanted is not None or self.down is not None:
            said = f"the firewall table inet hostbox was {what}: loaded {self.path}"
            logging.warning("%s again", said)
        self.wanted, self.down = listed, None

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception:
                logging.exception("a firewall check failed")
            await self._sleep(CHECK_SECONDS)
