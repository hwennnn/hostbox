"""Who holds each desktop's controls, in memory: a new instance starts with agent.
Nothing else changes controller, and each read settles the 30-second lapse first."""

from asyncio import Event, Lock
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from weakref import WeakValueDictionary

LAPSE = timedelta(seconds=30)


@dataclass
class Control:
    instance_id: str
    since: datetime
    controller: str = "agent"
    holder: str | None = None
    passing: bool = False  # The holder's input passes: the agent's action has ended.
    quiet: datetime | None = None  # Since then the holder has had no viewer open.
    asked: dict | None = None
    viewers: Counter = field(default_factory=Counter)
    acting: object = None
    idle: Event = field(default_factory=Event)
    ending: int = 0  # Takeovers still ending the agent's input in the guest.
    ended: Event = field(default_factory=Event)
    epoch: int = 0

    def __post_init__(self) -> None:
        self.idle.set()
        self.ended.set()

    def settle(self, now: datetime) -> "Control":
        quiet = self.quiet and self.quiet + LAPSE
        if self.holder and not self.viewers[self.holder] and quiet <= now:
            self.controller, self.holder, self.passing = "agent", None, False
            self.since, self.epoch = quiet, self.epoch + 1
        return self

    def take(self, session: str, now: datetime) -> int:
        if self.settle(now).controller == "agent":
            self.since = now
        self.controller, self.holder, self.passing = "human", session, False
        self.quiet, self.epoch = now, self.epoch + 1
        return self.epoch

    def ready(self, epoch: int) -> None:
        self.passing = self.passing or epoch == self.epoch

    def give(self, session: str, now: datetime) -> None:
        if self.settle(now).holder == session:
            self.controller, self.holder, self.passing = "agent", None, False
            self.since, self.epoch, self.asked = now, self.epoch + 1, None

    def may_act(self, session: str, now: datetime) -> bool:
        return self.settle(now).passing and self.holder == session

    def opened(self, session: str) -> None:
        self.viewers[session] += 1

    def closed(self, session: str, now: datetime) -> None:
        self.settle(now).viewers[session] -= 1
        if not self.viewers[session] and session == self.holder:
            self.quiet = now


class Controls(dict[str, Control]):
    def __init__(self):
        super().__init__()
        self.locks = WeakValueDictionary()
        self.clock = lambda: datetime.now(UTC)

    def lock(self, machine_id: str) -> Lock:
        return self.locks.setdefault(machine_id, Lock())

    def of(self, machine_id: str, instance_id: str) -> Control:
        held = self.get(machine_id)
        if held is None or held.instance_id != instance_id:
            held = self[machine_id] = Control(instance_id, self.clock())
        return held.settle(self.clock())
