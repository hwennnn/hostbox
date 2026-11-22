"""What a rerun keeps when config.toml is gone or torn: what the host still holds."""

import json
import re
import tomllib
from collections.abc import Callable

from hostbox.host.box import Box, Failed
from hostbox.host.own import BACKUPS, CONFIG, DATABASE, database_id
from hostbox.host.release import numbers
from hostbox.host.uids import SUBUID, guest_block, span
from hostbox.host.units import MARK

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


def recalled(box: Box, serving: Callable[[Box], list[str]]) -> tuple[str, str]:
    """A config of what the host proves, which the run completes and writes whole,
    and one line that says where each part came from and what is lost."""
    version, old = at_upgrade(box)
    lines, kept = [MARK.rstrip("\n")], []
    made = database_id(box.at(DATABASE), "SELECT runtime FROM meta")
    if runtime := made or old.get("runtime"):
        lines.append(f"runtime = {json.dumps(runtime)}")
        kept.append(f"runtime {runtime} from the {'database' if made else 'backup'}")
    for name, keys in SECTIONS.items() if old else ():
        keys += ("dedicated",) if old[name].get("dedicated") is True else ()
        # Off is the owner's choice for the whole host: a rerun never sets them again.
        keys += ("dirty_limits",) if old[name].get("dirty_limits") is False else ()
        keys += ("mem_mib",) if "mem_mib" in old[name] else ()
        lines += [f"[{name}]", *(f"{k} = {json.dumps(old[name][k])}" for k in keys)]
    if old:
        kept.append(f"the pool as it was at the upgrade from {version}")
    if block := guest_block(box):
        lines += ["[guests]", f"first_uid = {block.first}"]
        kept.append(f"guest uids {span(block)} from {SUBUID}")
    if serving(box) and (name := tailnet_name(box)):
        lines += ["[server]", f"allowed_hosts = [{json.dumps(name)}]"]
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
    return "\n".join(lines) + "\n", said
