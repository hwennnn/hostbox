"""Describe the serving host's capacity, limits and isolation boundary."""

from dataclasses import dataclass

from hostbox.domain import types as t


@dataclass(frozen=True, kw_only=True)
class Host:
    budget: t.Budget
    max_queue: int = 1000
    max_machine_mem_mib: int = 2048
    max_machine_vcpus: int = 2
    disk_budget_gib: int = 20
    allowed_hosts: tuple[str, ...] = ()
    runtime_version: str | None = None
    boundary: str = "shared_kernel"
    nested: bool = False
    statement: str = "Isolation: none. The fake runtime runs no guest."
