"""Report progress and elapsed time for nested installation steps."""

import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic

STILL_SECONDS = 30
TABLE_ROWS = 8


class Steps:
    """Each long step of an install says what it waits for, a `still` line after
    each `still` seconds with nothing said, and its seconds when it ends."""

    def __init__(
        self, clock: Callable[[], float] = monotonic, tick=1.0, still=STILL_SECONDS
    ):
        self.clock, self.tick, self.still = clock, tick, still
        self.took: dict[str, float] = {}
        self.last, self.now = 0.0, ""
        self.within: tuple[str, float] | None = None

    def say(self, line: str) -> None:
        print(f"hostbox: {line}", file=sys.stderr, flush=True)

    def heard(self) -> None:
        self.last = self.clock()

    def record(self, name: str, seconds: float) -> None:
        self.took[name] = self.took.get(name, 0.0) + seconds

    def begun(self, name: str) -> None:
        """A step of the step that runs now began, so a `still` line names it."""
        self.within = (name, self.clock())

    def inside(self, name: str, seconds: float) -> None:
        """A step of the step that runs now, counted once: its own row, and off
        the row of the step it is in."""
        self.within = None
        self.record(name, seconds)
        self.record(self.now, -seconds)

    @contextmanager
    def __call__(
        self, name: str, progress: Callable[[], str] = lambda: ""
    ) -> Iterator[None]:
        """`progress` says how far it got, for its `still` lines."""
        self.say(f"{name} ...")
        start = self.last = self.clock()
        done = threading.Event()
        watch = threading.Thread(target=self.watch, args=(name, start, done, progress))
        watch.start()
        self.now, self.within = name, None
        try:
            yield
        finally:
            done.set()
            watch.join()
            # A step that failed took its time too.
            seconds = self.clock() - start
            self.record(name, seconds)
            if seconds >= 1:
                self.say(f"{name} took {seconds:.0f} s")

    def watch(self, name: str, start: float, done: threading.Event, progress) -> None:
        while not done.wait(self.tick):
            if (now := self.clock()) - self.last >= self.still:
                doing, since = self.within or (name, start)
                got = progress()
                got = f", {got}" if got else ""
                self.say(f"still {doing}, {now - since:.0f} s so far{got}")
                self.last = now

    def table(self) -> list[str]:
        slowest = sorted(self.took.items(), key=lambda took: -took[1])[:TABLE_ROWS]
        width = max((len(name) for name, _ in slowest), default=0)
        digits = len(f"{slowest[0][1]:.0f}") if slowest else 0
        rows = [f"  {name.ljust(width)}  {s:{digits}.0f} s" for name, s in slowest]
        return ["Where the time went:", *rows] if rows else []
