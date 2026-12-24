"""Maintain Docker references that protect images and volumes from pruning."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from hostbox.engine.reconciler import TICK_SECONDS
from hostbox.runtime import base

HOLD_SECONDS = TICK_SECONDS


async def keep_held(hold: Callable[[], Awaitable[None]], sleep=asyncio.sleep) -> None:
    """At start and then each reconciler tick, so a holder another tool's prune took
    comes back, and a version built since or a volume made before holders gets one."""
    while True:
        try:
            await hold()
        except base.RuntimeUnavailable as why:
            logging.warning("cannot keep the holders: %s", why)
        except Exception:
            logging.exception("keeping the holders failed")
        await sleep(HOLD_SECONDS)
