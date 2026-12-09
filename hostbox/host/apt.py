"""apt-get, which refuses at once while another apt holds its lock, as Ubuntu's daily
unattended-upgrades does for minutes, on a fresh server too."""

import re
import time
from collections.abc import Sequence

from hostbox.host.box import Box, Failed

HOLDER = r"(?: It is held by (process \d+ \(.*?\)))?"
LOCKED = re.compile(rf"Could not get lock (\S+?)\.?{HOLDER}(?:\s|$)")
WAIT_MINUTES = 10
PAUSE = 5.0
clock, sleep = time.monotonic, time.sleep


def apt_get(box: Box, args: Sequence[str]) -> str:
    """Its stdout, once no other apt holds the lock it needs, for up to 10 minutes."""
    argv, said = ("apt-get", *args), False
    deadline = clock() + WAIT_MINUTES * 60
    while True:
        try:
            return box.run(argv)
        except Failed as why:
            if not (held := LOCKED.search(str(why))):
                raise
            lock, holder = held[1], held[2] or "another process"
            if clock() >= deadline:
                raise Failed(
                    f"{holder} held {lock} for {WAIT_MINUTES} minutes, so "
                    f"{' '.join(argv)} could not run: run this again once it ends"
                ) from why
            if not said:
                box.steps.say(f"{holder} holds {lock}, so apt-get waits for it, "
                              f"for up to {WAIT_MINUTES} minutes")  # fmt: skip
                said = True
            sleep(PAUSE)
