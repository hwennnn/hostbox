import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from time import monotonic

STILL_SECONDS = 30
TABLE_ROWS = 8


class Steps:
    """Each long step of an install says what it waits for, a `still` line after
    each 30 seconds with nothing said, and its seconds when it ends."""

    def __init__(self, clock: Callable[[], float] = monotonic, tick: float = 1.0):
        self.clock, self.tick = clock, tick
        self.took: dict[str, float] = {}
        self.last, self.now = 0.0, ""

    def say(self, line: str) -> None:
        print(f"hostbox: {line}", file=sys.stderr, flush=True)

    def heard(self) -> None:
        self.last = self.clock()

    def record(self, name: str, seconds: float) -> None:
        self.took[name] = self.took.get(name, 0.0) + seconds

    def inside(self, name: str, seconds: float) -> None:
        """A step of the step that runs now, counted once: its own row, and off
        the row of the step it is in."""
        self.record(name, seconds)
        self.record(self.now, -seconds)

    @contextmanager
    def __call__(self, name: str) -> Iterator[None]:
        self.say(f"{name} ...")
        start = self.last = self.clock()
        done = threading.Event()
        watch = threading.Thread(target=self.watch, args=(name, start, done))
        watch.start()
        self.now = name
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

    def watch(self, name: str, start: float, done: threading.Event) -> None:
        while not done.wait(self.tick):
            if (now := self.clock()) - self.last >= STILL_SECONDS:
                self.say(f"still {name}, {now - start:.0f} s so far")
                self.last = now

    def table(self) -> list[str]:
        slowest = sorted(self.took.items(), key=lambda took: -took[1])[:TABLE_ROWS]
        width = max((len(name) for name, _ in slowest), default=0)
        digits = len(f"{slowest[0][1]:.0f}") if slowest else 0
        rows = [f"  {name.ljust(width)}  {s:{digits}.0f} s" for name, s in slowest]
        return ["Where the time went:", *rows] if rows else []
