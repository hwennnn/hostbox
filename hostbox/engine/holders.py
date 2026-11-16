import asyncio
import logging
from collections.abc import Awaitable, Callable

from hostbox.runtime import base

HOLD_SECONDS = 60


async def keep_held(hold: Callable[[], Awaitable[None]], sleep=asyncio.sleep) -> None:
    """At start and then each minute, so a holder another tool's prune took comes
    back, and a version built since gets one."""
    while True:
        try:
            await hold()
        except base.RuntimeUnavailable as why:
            logging.warning("cannot hold the templates: %s", why)
        except Exception:
            logging.exception("holding the templates failed")
        await sleep(HOLD_SECONDS)
