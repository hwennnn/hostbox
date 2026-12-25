"""Describe the features a runtime can offer a machine."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Capabilities:
    suspend: bool
    live_snapshot: bool
    disk_limit: bool
    root_in_guest: bool
    overhead_mib: int
    copy_on_write: bool = False


DOCKER = Capabilities(False, False, False, False, 7)
