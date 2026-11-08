from dataclasses import dataclass


@dataclass(frozen=True)
class Capabilities:
    suspend: bool
    live_snapshot: bool
    disk_limit: bool
    root_in_guest: bool
    overhead_mib: int


DOCKER = Capabilities(False, False, False, False, 0)
