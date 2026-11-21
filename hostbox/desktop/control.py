"""Who holds each desktop's controls, in memory: a new instance starts with agent."""

from asyncio import Lock
from dataclasses import dataclass
from datetime import datetime
from weakref import WeakValueDictionary


@dataclass
class Control:
    instance_id: str
    since: datetime
    controller: str = "agent"
    holder: str | None = None


class Controls(dict[str, Control]):
    def __init__(self):
        super().__init__()
        self.locks = WeakValueDictionary()

    def lock(self, machine_id: str) -> Lock:
        return self.locks.setdefault(machine_id, Lock())

    def of(self, machine_id: str, instance_id: str, now: datetime) -> Control:
        held = self.get(machine_id)
        if held is None or held.instance_id != instance_id:
            held = self[machine_id] = Control(instance_id, now)
        return held
