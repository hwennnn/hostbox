"""What a rerun keeps when config.toml is gone or torn: what the host still holds."""

import json
import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass

from hostbox.host.box import Box, Failed, read
from hostbox.host.own import BACKUPS, CONFIG, DATABASE, SLICE, database_id
from hostbox.host.plan import Pool, budget_of
from hostbox.host.release import numbers
from hostbox.host.uids import SUBUID, guest_block, span
from hostbox.host.units import GUEST_SLICE, MARK

SAVED = re.compile(r"\.(\d+(?:\.\d+)*)\.json")
POOL = ("max_instances", "mem_budget_mib", "vcpu_budget")
SECTIONS = {"pool": POOL, "limits": ("max_machine_mem_mib", "disk_budget_gib")}


def whole(config: dict) -> bool:
    """Every part a rerun reads back, as the installer writes them."""
    parts = {name: config.get(name) for name in SECTIONS}
    return isinstance(config.get("runtime"), str) and all(
        isinstance(part, dict) and set(SECTIONS[name]) <= part.keys()
        for name, part in parts.items()
    )


def at_upgrade(box: Box) -> tuple[str, dict]:
    """The config the newest upgrade saved beside its backup, and its version."""
    saved = box.at(BACKUPS).glob(".*.json")
    found = {m[1]: path for path in saved if (m := SAVED.fullmatch(path.name))}
    for version in sorted(found, key=numbers, reverse=True):
        try:
            config = tomllib.loads(json.loads(found[version].read_text())[CONFIG])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if whole(config):
            return version, config
    return "", {}


def tailnet_name(box: Box) -> str:
    try:
        said = json.loads(box.run(("tailscale", "status", "--json")))
        return said["Self"]["DNSName"].rstrip(".").lower()
    except (Failed, ValueError, KeyError, TypeError, AttributeError):
        return ""


def cpus_in(listed: str) -> int:
    """How many CPUs `0-N`, as the slice is written, names, or 0."""
    found = re.fullmatch(r"0(?:-(\d+))?", listed.strip())
    return int(found[1] or 0) + 1 if found else 0


def cpu_set(listed: str) -> frozenset[int] | None:
    """The CPUs a kernel list such as `0-1,4` names, or None where it is not one."""
    one = r"([0-9]{1,4})(?:-([0-9]{1,4}))?"
    parts = [re.fullmatch(one, p) for p in listed.split(",")]
    if not all(parts) or any(int(m[2] or m[1]) < int(m[1]) for m in parts):
        return None
    return frozenset(c for m in parts for c in range(int(m[1]), int(m[2] or m[1]) + 1))


@dataclass(frozen=True)
class Recalled:
    """What the host proves, held in memory until the run is accepted. `memory` and
    `cpus` are what the slice applies, 0 for none, and `differs` says the running
    slice enforces other limits than its unit."""

    config: dict
    said: str
    memory: int
    cpus: int
    differs: bool = False


def unit_limits(unit: str) -> tuple[int, int]:
    """The `MemoryMax` in MiB and the CPUs a slice's unit gives, 0 for none."""
    mib = re.search(r"^MemoryMax=(\d+)M$", unit, re.M)
    cpus = re.search(r"^AllowedCPUs=(\S+)$", unit, re.M)
    return int(mib[1]) if mib else 0, cpus_in(cpus[1] if cpus else "")


def running_limits(box: Box) -> tuple[int, str] | None:
    """The running slice's `memory.max` in MiB, 0 for none, and `cpuset.cpus`."""
    live = f"/sys/fs/cgroup/{GUEST_SLICE}"
    if not (limit := read(box, f"{live}/memory.max").strip()):
        return None
    mib = int(limit) >> 20 if limit.isdigit() else 0
    return mib, read(box, f"{live}/cpuset.cpus").strip()


def disagree(live: tuple[int, str] | None, unit: tuple[int, int]) -> bool:
    """Whether the running slice enforces other limits than its unit: CPUs it does
    not say are never taken as the unit's."""
    cpus = unit[1] and live and cpu_set(live[1]) != frozenset(range(unit[1]))
    return live is not None and (live[0] != unit[0] or bool(cpus))


def drifted(box: Box, unit: str) -> bool:
    return disagree(running_limits(box), unit_limits(unit))


def applied(box: Box) -> tuple[int, int, str, str]:
    """The budget the slice's `MemoryMax` was written from, and its CPUs: its unit's
    on disk, which every start and boot applies, or else the running slice's; and
    what the running slice enforces where it differs from the unit."""
    live, (mib, cpus) = running_limits(box), unit_limits(read(box, SLICE))
    if mib:
        said = ""
        if live and disagree(live, (mib, cpus)):
            listed = live[1] if cpu_set(live[1]) is not None else "that cannot be read"
            said = f"{live[0]} MiB and CPUs {listed}"
        return budget_of(mib), cpus, f"{GUEST_SLICE} on disk", said
    if live:
        return budget_of(live[0]), cpus_in(live[1]), f"the running {GUEST_SLICE}", ""
    return 0, 0, f"{GUEST_SLICE} on disk", ""


def recalled(box: Box, serving: Callable[[Box], list[str]]) -> Recalled:
    """A config of what the host proves, which the run completes, and one line that
    says where each part came from and what is lost."""
    version, old = at_upgrade(box)
    config, kept = {}, []
    memory, cpus, where, enforced = applied(box)
    if memory:
        chose = old and old["pool"].get("mem_mib") == memory
        kept.append(
            f"{memory} MiB for machines from the MemoryMax of {where}, and "
            + (f"--pool-mem-mib chose it, as the upgrade from {version} records"
               if chose else "whether --pool-mem-mib chose it is not known")
        )  # fmt: skip
    made = database_id(box.at(DATABASE), "SELECT runtime FROM meta")
    if runtime := made or old.get("runtime"):
        config["runtime"] = runtime
        kept.append(f"runtime {runtime} from the {'database' if made else 'backup'}")
    for name, keys in SECTIONS.items() if old else ():
        keys += ("dedicated",) if old[name].get("dedicated") is True else ()
        # Off is the owner's choice for the whole host: a rerun never sets them again.
        keys += ("dirty_limits",) if old[name].get("dirty_limits") is False else ()
        keys += ("mem_mib",) if memory and old[name].get("mem_mib") == memory else ()
        config[name] = {key: old[name][key] for key in keys}
    if old:
        kept.append(f"the pool as it was at the upgrade from {version}")
    if block := guest_block(box):
        config["guests"] = {"first_uid": block.first}
        kept.append(f"guest uids {span(block)} from {SUBUID}")
    if serving(box) and (name := tailnet_name(box)):
        config["server"] = {"allowed_hosts": [name]}
        kept.append(f"the name {name} from tailscale serve")
    lost = (
        f"a resize since the upgrade from {version} is not known: sudo hostbox host "
        "resize sizes the pool again"
        if old
        else "not whether this host was dedicated, or its pool, which is sized "
        "afresh: run the installer again with --dedicated if it was"
    )
    said = f"{CONFIG} was missing or torn; it is written again with "
    said += f"{', '.join(kept) or 'nothing the host still holds'}; {lost}"
    if enforced:
        said += (
            f"; the running {GUEST_SLICE} enforces {enforced}, which a drop-in or "
            "a run that did not finish left: the unit is what every start and boot "
            "applies, so it stands, and the run asks before it applies it"
        )
    if not memory:
        said += (
            "; nothing on the host holds the memory machines may use, so the run "
            "asks before it sets it"
        )
    return Recalled(config, said, memory, cpus, bool(enforced))


def written(config: dict, pool: Pool) -> str:
    """The recovered config with the pool the run decided on, once it is accepted."""
    config = config | {
        name: config.get(name, {}) | {key: getattr(pool, key) for key in keys}
        for name, keys in SECTIONS.items()
    }
    chosen = {"mem_mib": pool.mem_budget_mib} if pool.mem_chosen else {}
    kept = {k: v for k, v in config["pool"].items() if k != "mem_mib"}
    config["pool"] = kept | chosen
    lines = [MARK.rstrip("\n")]
    lines += [f"{k} = {json.dumps(v)}" for k, v in config.items() if type(v) is str]
    for name, part in ((k, v) for k, v in config.items() if type(v) is dict):
        lines += [f"[{name}]", *(f"{k} = {json.dumps(v)}" for k, v in part.items())]
    return "\n".join(lines) + "\n"
