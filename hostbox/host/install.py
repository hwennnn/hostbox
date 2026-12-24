"""Plan and apply installation, upgrade and removal on a Linux host."""

import json
import os
import re
import secrets
import shutil
import sqlite3
import tomllib
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack, closing, suppress
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from os.path import lexists
from pathlib import Path, PurePosixPath

from hostbox import durable
from hostbox.host import boot, builds, checks, debian, dirty, self_test, undo, volumes
from hostbox.host.apt import apt_get
from hostbox.host.box import Box, Failed, fits, read, temporary
from hostbox.host.changes import listed, others, taken_from_others
from hostbox.host.checks import (
    WAVED_WHEN_INSTALLED,
    Report,
    Verdict,
    dockers_repository,
    engine_refusal,
    pool_made,
    report,
    unjudged,
    version_refusal,
)
from hostbox.host.disk import (
    FRESH,
    MOUNTS,
    make_pool,
    mount_pool,
    mount_to_purge,
    owned_pool,
    pool_room,
    pool_unit,
    remove_pool,
    try_unmount,
)
from hostbox.host.docker_ce import PACKAGES as DOCKER_CE
from hostbox.host.docker_ce import add as add_repository
from hostbox.host.docker_ce import foreign as foreign_repository
from hostbox.host.down import why_down
from hostbox.host.own import (
    APPLYING,
    BACKUPS,
    CONFIG,
    CONFIG_DIR,
    DATA,
    DATABASE,
    EXECS,
    INSTALL_ID,
    LINK,
    NEW_LINK,
    OPT,
    POOL_IMAGE,
    POOL_UNIT,
    PROVISIONAL,
    RUN,
    SERVICE,
    SETTINGS,
    SLICE,
    SYSCTL,
    TEMPLATES,
    TOKEN,
    UPGRADING,
    check_home,
    check_host,
    check_owner,
    check_places,
    check_schema,
    check_stack,
    database_id,
    guard_restart,
    homes,
    installed_here,
    installed_version,
    pinned,
    proves_execs,
    provisional,
    remove,
    remove_homes,
    remove_leftovers,
    remove_temporaries,
    remove_tree,
    retire_identity,
    saying,
    snapshot,
    spare,
    unmarked,
    unpin,
    write,
)
from hostbox.host.plan import (
    DEDICATED_RESERVE_GIB,
    DEFAULT_MACHINE_DISK_GIB,
    DISK_LEFT_FREE_GIB,
    Pool,
    Refused,
    SharedKernel,
    VirtualMachine,
    budget_in,
    held_pool,
    isolation,
    pick_runtime,
    pool_description,
    pool_image_gib,
    saved_pool,
)
from hostbox.host.probe import (
    ENGINE_VERSION,
    PORT,
    HostFacts,
    chosen_mem,
    held_writes,
)
from hostbox.host.recall import Recalled, drifted, recalled, whole, written
from hostbox.host.release import (
    Release,
    add_proxy,
    add_template,
    add_vm,
    check_proxy,
    check_unpacked,
    found_before,
    keep_tags,
    kept_before,
    kernel_place,
    labelled_before,
    link_for_sudo,
    make_newest,
    numbers,
    point_link,
    repo_tags,
    unhold,
    unlink_for_sudo,
    unpack,
    unpacked,
)
from hostbox.host.uids import chosen, reserve
from hostbox.host.units import FIREWALL_PATH, render_units
from hostbox.host.units import GUEST_SLICE as GUESTS
from hostbox.lock import holder
from hostbox.runtime import microvm_net as net
from hostbox.runtime.uid_claims import UidBlock, configured
from hostbox.store.store import META, MIGRATIONS, SCHEMA_VERSION, Store, migrate

INSTALL_LABEL = "hostbox.install"
PID_FILE = "/run/hostbox/hostboxd.pid"
UNITS = (SERVICE, SLICE)
FINISH = "Run the upgrade again to finish, or hostbox host upgrade --rollback"
NO_VM = ("this release carries no Firecracker", "install from a release that does")
KEPT = (
    "this host was installed on Docker, and an upgrade keeps its machines there",
    "delete its machines",
)
Wall = VirtualMachine | SharedKernel
EXPOSE_LATER = 'to reach it inside your tailnet later, run "sudo hostbox host expose"'
PAIR_LATER = 'run "sudo hostbox pair --host=." on the host for a code'
THEN = "then: hostbox token create laptop"
THEN_THERE = f"{THEN}, or on this host: sudo hostbox token create laptop"
THEN_HERE = "then, on this host: sudo hostbox token create laptop"


@dataclass(frozen=True)
class Options:
    """Record which changes the operator has allowed during installation."""

    force: bool = False
    adopt: bool = False
    resize: bool = False
    expose: bool = False
    require_vm: bool = False
    runtime: str | None = None
    dedicated: bool = False
    pool_gib: int | None = None
    dirty_limits: bool | None = None
    mem_mib: int | None = None
    measure_dirty_limits: bool = False


@dataclass(frozen=True)
class Done:
    """Describe the installed host and the changes made by this run."""

    install_id: str
    statement: str
    url: str | None
    changed: tuple[str, ...]
    facts: HostFacts


def seed(path: Path, install_id: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.touch(mode=0o600)
    database = sqlite3.connect(path)
    with database:
        database.execute(META)
        sql = """INSERT INTO meta (install_id, schema_version)
                 SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM meta)"""
        database.execute(sql, (install_id, SCHEMA_VERSION))
    database.close()
    Store(path).close()


def preflight(found: Report, existing: bool, force: bool) -> None:
    waved = {"Distribution"} if force else set()
    if existing:
        waved |= WAVED_WHEN_INSTALLED
    stops = [
        f"{finding.check}: {finding.said}"
        for finding in found.findings
        if finding.verdict is Verdict.STOP and finding.check not in waved
    ]
    if stops:
        raise Refused("; ".join(stops))


def wall_for(facts: HostFacts, options: Options, release: Release) -> Wall:
    wanted, apple = (options.runtime, options.require_vm), facts.apple_vm
    no_boot = options.runtime == "docker" or (apple and options.runtime is None)
    if no_boot or facts.kvm_failed:
        return pick_runtime(facts.kvm_failed, False, facts.virt, *wanted, apple)
    if not release.vm:
        if options.require_vm or options.runtime == "firecracker":
            raise Refused(f"{NO_VM[0]}, so a virtual machine cannot be required")
        return SharedKernel(*NO_VM)
    why = boot.failure(release)
    if why:
        print(f"The test microVM failed: {why}.")
    return pick_runtime(None, why is None, facts.virt, *wanted, apple)


def kept_wall(
    box: Box, facts: HostFacts, release: Release, options: Options, config=None
) -> Wall:
    """An upgrade, a resize, and a rerun with machines keep the host's runtime."""
    config = saved_config(box) if config is None else config
    if config.get("runtime") == "firecracker":
        if not release.vm or options.runtime == "docker":
            why = NO_VM[0] if not release.vm else "an upgrade keeps its machines there"
            raise Refused(f"this host runs Firecracker, and {why}")
        return VirtualMachine()
    if options.require_vm or options.runtime == "firecracker":
        raise Refused("an upgrade keeps this host on Docker, its runtime")
    if options.runtime == "docker" or facts.kvm_failed or not release.vm:
        return wall_for(facts, options, release)
    return SharedKernel(*KEPT)


def rerun_wall(
    box: Box, facts: HostFacts, options: Options, release: Release, config: dict
) -> Wall:
    """A rerun keeps Firecracker unless the owner asks for Docker, and any runtime while
    a machine would be left on it. Only a Docker host with no machines picks again."""
    runtime = config.get("runtime")
    sql = "SELECT state FROM machines WHERE state <> 'deleted' LIMIT 1"
    machines = runtime and database_id(box.at(DATABASE), sql)
    if runtime == "firecracker" and (machines or options.runtime != "docker"):
        wall = kept_wall(box, facts, release, options, config)
        if why := boot.failure(release):
            stays = "this host runs Firecracker, and the test microVM failed"
            raise Refused(f"{stays}: {why}")
        return wall
    if machines:
        return kept_wall(box, facts, release, options, config)
    return wall_for(facts, options, release)


def add_base(box: Box, home: Path, release: Release, wall: Wall) -> None:
    with box.steps("loading the base image"):
        if isinstance(wall, VirtualMachine):
            add_vm(box, home, release)
        else:
            add_template(box, home, release, "base")
            add_proxy(box, release)


def engine_here(facts: HostFacts, wall: Wall) -> bool:
    vm = isinstance(wall, VirtualMachine)
    return vm or bool(facts.docker_version) or facts.docker_engine


def manager(box: Box, facts: HostFacts) -> str | None:
    known = checks.MANAGERS.get(checks.family(facts))
    return known or ("apt-get" if box.asks("apt-get", "--version") else None)


def repository(facts: HostFacts, wall: Wall) -> str | None:
    return None if isinstance(wall, VirtualMachine) else dockers_repository(facts)


def needed(box: Box, facts: HostFacts, wall: Wall) -> list[str]:
    """The distribution's packages to install; Docker CE comes from Docker's."""
    wanted, repo = [], repository(facts, wall)
    if not engine_here(facts, wall) and not repo:
        apt = manager(box, facts) == "apt-get"
        engine = "docker.io" if apt else "Docker Engine"
        wanted.append(checks.ENGINE_PACKAGES.get(checks.family(facts), engine))
    if repo and not box.asks("curl", "--version"):
        wanted.append("curl")
    if not box.asks("nft", "--version"):
        wanted.append("nftables")
    if not box.asks("xfs_quota", "-V"):
        wanted.append("xfsprogs")
    return wanted


def unpackaged(box: Box, facts: HostFacts, wall: Wall) -> str | None:
    """Why the installer cannot install what this host lacks, asked before it changes
    anything."""
    wanted = needed(box, facts, wall)
    if not wanted or manager(box, facts):
        return None
    one = len(wanted) == 1
    return (
        f"{', '.join(wanted)} {'is' if one else 'are'} not installed, and the "
        "installer installs packages only with apt-get or dnf: install "
        f"{'it' if one else 'them'}, then run this again"
    )


def fetched(box: Box, dnf: bool, names: Sequence[str]) -> None:
    if not dnf:
        with box.steps("fetching the package lists"):
            apt_get(box, ("update",))
    with box.steps(f"installing {', '.join(names)}"):
        if dnf:
            box.run(("dnf", "install", "-y", *names))
        else:
            apt_get(box, ("install", "-y", "--no-remove", *names))


def packages(box: Box, facts: HostFacts, wall: Wall) -> None:
    """Docker's repository goes in first, so one fetch takes it all, unless curl,
    which fetches its key, is to be installed."""
    wanted, repo = needed(box, facts, wall), repository(facts, wall)
    dnf, late = manager(box, facts) == "dnf", repo and "curl" in wanted
    ours = DOCKER_CE if repo else ()
    if wanted or ours:
        box.steps.say(f"not installed: {', '.join([*wanted, *ours])}")
    if repo and not late:
        add_repository(box, repo)
    if names := [*wanted, *(() if late else ours)]:
        fetched(box, dnf, names)
    if late:
        add_repository(box, repo)
        fetched(box, dnf, ours)
    if not facts.docker_version and not isinstance(wall, VirtualMachine):
        with box.steps("starting Docker"):
            box.run(("systemctl", "enable", "--now", "docker"))
        if refused := engine_judged(box):
            raise Refused(refused)


def engine_judged(box: Box, version: str = "") -> str | None:
    """Why the engine that should answer now cannot carry the Docker runtime, from
    the version the probe read, or else from what `docker version` says now."""
    try:
        version = version or box.run(ENGINE_VERSION).strip()
    except Failed as why:
        return unjudged(str(why))
    return version_refusal(version)


def add_user(box: Box) -> None:
    if not box.asks("getent", "passwd", "hostbox"):
        shell = "/usr/sbin/nologin"
        box.run(("useradd", "--system", "--user-group", "--shell", shell, "hostbox"))


def first_id(box: Box) -> None:
    """A first install writes its id before it makes anything that outlives it, so
    an uninstall claims what a run that stopped part way made, and marks it
    provisional until the pool's mount has shown whether a database names another."""
    if not read(box, INSTALL_ID).strip():
        made = f"{uuid.uuid4()}\n"
        write(box, PROVISIONAL, made)
        write(box, INSTALL_ID, made)


def identity(box: Box, adopted: bool) -> str:
    database = box.at(DATABASE)
    install_id, fresh = read(box, INSTALL_ID).strip(), provisional(box)
    if database.exists() and (adopted or fresh or not install_id):
        if (found := database_id(database)) not in (None, install_id):
            self_test.adopting(box)
        install_id = found or install_id
    install_id = install_id or str(uuid.uuid4())
    write(box, INSTALL_ID, f"{install_id}\n")
    if not database.exists():
        seed(database, install_id)
    remove(box, PROVISIONAL)
    return install_id


def owner_token(box: Box) -> None:
    token = read(box, TOKEN) or f"hbo_{secrets.token_urlsafe(32)}"
    write(box, TOKEN, token, 0o640, "hostbox")
    os.chown(box.at(CONFIG_DIR), os.geteuid(), box.gid("hostbox"))
    box.at(CONFIG_DIR).chmod(0o750)


def rendered(
    box: Box, pool: Pool, wall: Wall, facts: HostFacts, names: Sequence[str]
) -> dict[str, str]:
    kept = read(box, SYSCTL) if box.at(SYSCTL).exists() else None
    if kept is None and saved_config(box).get("runtime"):
        kept = ""  # installed, and its file lost: what it replaced is unknown
    before = dirty.recorded(kept, facts.dirty, facts.dirty_limits)
    on, held = facts.dirty_limits, facts.dirty_held
    files = render_units(pool, wall, facts.quota_mount, on, before, held)
    table = said(wall, facts)
    extra = [
        "\n[isolation]",
        f"boundary = {json.dumps(table['boundary'])}",
        f"nested = {json.dumps(table['nested'])}",
        f"statement = {json.dumps(table['statement'])}",
    ]
    if (block := guests(facts)) != configured({}):
        extra += ["\n[guests]", f"first_uid = {block.first}"]
    if names:
        extra += ["\n[server]", f"allowed_hosts = {json.dumps(list(names))}"]
    return files | {CONFIG: files[CONFIG] + "\n".join(extra) + "\n"}


def said(wall: Wall, facts: HostFacts) -> dict[str, object]:
    nested, disk_limit = facts.virt != "none", facts.quota_mount
    return isolation(wall, nested, disk_limit, facts.apple_vm)


def saved_config(box: Box) -> dict:
    try:
        return tomllib.loads(read(box, CONFIG))
    except ValueError:  # Not TOML, or not text: a power loss leaves either.
        return {}


def allowed_hosts(config: dict) -> list[str]:
    return config.get("server", {}).get("allowed_hosts", [])


def measured(box: Box, facts: HostFacts, asked: bool = False) -> HostFacts:
    """Measured once, then what the config records, unless the owner asks again."""
    held, now = held_writes(saved_config(box)), dirty.running(box.root) or facts.dirty
    if not asked and (held is not None or dirty.paired(now)):  # never lifts by itself
        return replace(facts, dirty_held=held)
    fresh, why = dirty.measure(box, now, facts.dirty_file, DATA)
    if fresh is None:
        box.steps.say(f"The measurement did not finish: {why}, so it decides nothing.")
    held = held if fresh is None else fresh
    return replace(facts, dirty_held=held, dirty_fresh=fresh is not None)


def dirty_off(box: Box, facts: HostFacts, options: Options) -> HostFacts:
    now, text = dirty.running(box.root), read(box, SYSCTL)
    asked = options.dirty_limits is False
    asked = asked or options.measure_dirty_limits and facts.dirty_fresh
    # Only where the file set them before this run: the same values are else an owner's.
    asked = bool(asked) and dirty.sets(facts.dirty_file or "")
    if facts.dirty_limits or not (back := dirty.put_back(box.run, text, now, asked)):
        return facts
    box.steps.say(back)
    now, text = dirty.running(box.root) or facts.dirty, read(box, SYSCTL)
    return replace(facts, dirty=now, dirty_file=text)  # what the report reads


def dirty_choice(box: Box, facts: HostFacts, options: Options, config=None):
    """An install, a rerun and an upgrade decide the dirty limits alike."""
    facts = measured(box, facts, asked := options.measure_dirty_limits)
    facts = kept_rule(box, facts, options, config)
    if (facts.dirty_fresh or not asked) and (line := dirty.found_line(facts)):
        box.steps.say(line)
    return facts


def kept_rule(box: Box, facts: HostFacts, options: Options, config=None) -> HostFacts:
    """What an install is, dedicated, its guests' uids, and the dirty limits, every
    later run keeps."""
    config = saved_config(box) if config is None else config
    kept = config.get("pool", {}).get("dedicated") is True
    uids = facts.guest_uids
    if config.get("runtime") or "guests" in config:
        uids = configured(config)
    dedicated = facts.dedicated or options.dedicated or kept
    dirty, held = options.dirty_limits, facts.dirty_held
    measure = facts.dirty_fresh and options.measure_dirty_limits
    measure = measure or not config.get("runtime")
    if dirty is None and held is not None and measure:
        dirty = not held
    if dirty is None and config.get("runtime"):
        dirty = config.get("pool", {}).get("dirty_limits", True) is not False
    if dirty is None:
        dirty = dedicated or not others(facts)
    mem = options.mem_mib or chosen_mem(config)
    return replace(
        facts, dedicated=dedicated, guest_uids=uids, dirty_limits=dirty, mem_choice=mem
    )


def guests(facts: HostFacts) -> UidBlock:
    """The block the config records, or for a new install the one chosen now."""
    ids = facts.passwd + facts.group
    block = facts.guest_uids or chosen(ids, facts.subuid, facts.subgid)[0]
    if block is None:
        raise Refused("no block of guest uids is free: run hostbox doctor")
    return block


def pool_for(config: dict, found: Report, resize: bool) -> Pool:
    if "pool" in config and "limits" in config and not resize:
        return saved_pool(config["pool"], config["limits"])
    if found.pool is None:
        stops = [
            f"{row.check}: {row.said}" for row in found.findings
            if row.verdict is Verdict.STOP and row.check in WAVED_WHEN_INSTALLED
        ]  # fmt: skip
        why = "the pool cannot be sized; run hostbox doctor"
        raise Refused("; ".join(stops) or why)
    return found.pool


def decided(
    config: dict, room: HostFacts, recovery: Recalled | None, sized: bool, alone: bool
) -> tuple[Pool, Pool]:
    """What the host applies now, and what the run applies. A recovery keeps every
    limit the backup or the slice records, and sizes by the rule only the rest, from
    the budget the slice holds even where it no longer fits, as doctor then says."""
    found = report(room)
    if recovery and recovery.memory:
        free = (room.mem_total_mib or 0) + room.swap_used_mib
        mem = chosen_mem(config)
        ample = report(replace(room, mem_available_mib=free, mem_choice=mem))
        now = held_pool(pool_for(config, ample, False), recovery.memory, whole(config))
    else:
        now = pool_for(config, found, False)
    fresh = pool_for(config, found, True) if sized else now
    if recovery and recovery.cpus:
        now = replace(now, slice_cpus=recovery.cpus)
    return replace(now, dedicated=alone), replace(fresh, dedicated=alone)


def unapplied(box: Box) -> list[str]:
    text = read(box, APPLYING)
    return json.loads(text) if text else []


def owe(box: Box, paths: Sequence[str]) -> list[str]:
    owed = list(dict.fromkeys([*unapplied(box), *paths]))
    write(box, APPLYING, json.dumps(owed))
    return owed


def lay_down(box: Box, files: dict[str, str]) -> list[str]:
    files = pool_unit(box, 'runtime = "firecracker"' in files.get(CONFIG, "")) | files
    stale = [
        path
        for path, text in files.items()
        if not fits(box.at(path), text)
        or path == SLICE and (pinned(box) or drifted(box, text))
    ]
    changed = owe(box, stale) if stale else unapplied(box)
    for path in stale:
        write(box, path, files[path])
    return changed


def apply(box: Box, changed: Sequence[str], pool: Pool) -> None:
    settle(box, changed, pool)
    start(box, changed)


def settle(box: Box, changed: Sequence[str], pool: Pool) -> None:
    if {*UNITS, POOL_UNIT} & set(changed):
        if SLICE in changed:
            unpin(box)
        box.run(("systemctl", "daemon-reload"))
    if SLICE in changed and box.asks("systemctl", "is-active", "--quiet", GUESTS):
        # Applies the limits to the running slice on every systemd; the drop-ins it
        # writes go at once, so the unit is the one source of them.
        box.run((
            "systemctl", "set-property", "--runtime", GUESTS,
            f"MemoryMax={pool.slice_memory_max_mib}M",
            f"AllowedCPUs=0-{pool.slice_cpus - 1}",
        ))  # fmt: skip
        unpin(box)
        box.run(("systemctl", "daemon-reload"))
    if SYSCTL in changed:
        box.run(("sysctl", "-p", str(box.at(SYSCTL))))


def on_disk(box: Box) -> None:
    """What the run made, and what the tools it ran wrote, such as the accounts and
    the units systemctl enabled, before it says it is done."""
    for place in (OPT, LINK, CONFIG_DIR, SERVICE, DATA):
        found = box.at(place)
        durable.syncfs(found if found.is_dir() else found.parent)


def start(box: Box, changed: Sequence[str]) -> None:
    if not box.asks("systemctl", "is-active", "--quiet", "hostboxd"):
        box.run(("systemctl", "enable", "--now", "hostboxd"))
    elif changed:
        box.run(("systemctl", "restart", "hostboxd"))
    box.ready()
    remove(box, APPLYING)


def pool_size(facts: HostFacts, gib: int | None) -> int:
    """The pool's size is the owner's to choose once, and every later run keeps it."""
    free, least = facts.disk_free_gib, pool_image_gib(DEFAULT_MACHINE_DISK_GIB)
    left = DEDICATED_RESERVE_GIB if facts.dedicated else DISK_LEFT_FREE_GIB
    most = free - left
    if gib is None or gib == facts.pool_gib:
        return 0
    if facts.pool_gib:
        raise Refused(
            f"hostbox's pool is {facts.pool_gib} GiB, and a rerun keeps it: nothing "
            "grows or shrinks it, so leave out --pool-gib, or delete every machine "
            "with hostbox host uninstall --purge and install again"
        )
    if facts.quota_mount or facts.data_mounted or not facts.data_empty:
        raise Refused(
            f"--pool-gib sizes the disk pool hostbox makes, and {DATA} is a mount "
            "already or holds files, so it makes none: leave out --pool-gib"
        )
    if least <= gib <= most:
        return gib
    why = (
        f"holds {budget_in(gib)} GiB of disks, under one default machine's "
        f"{DEFAULT_MACHINE_DISK_GIB} GiB"
        if gib < least
        else f"leaves {max(free - gib, 0)} of the {free} GiB free, under the {left} "
        "GiB that stays free for everything else"
    )
    fits = f"give --pool-gib {least} to {most}" if most >= least else (
        f"{free} GiB is free, so free {least + left - free} GiB more first"
    )  # fmt: skip
    raise Refused(f"a pool of {gib} GiB {why}: {fits}")


def install(
    box: Box, release: Release, facts: HostFacts, options: Options | None = None,
    confirm: Callable[[list[str]], bool] | None = None,
    resized: Callable[[Pool, Pool], bool] | None = None,
) -> Done:  # fmt: skip
    """`confirm` hears what a first install on a host with other work changes for the
    whole host, before anything changes, and says whether to go on. `resized` is
    asked as `hostbox host resize` asks, when a rerun sizes the pool again, or a
    recovery would apply limits the host does not apply now."""
    options = options or Options()
    check_host(box, options.adopt)
    check_owner(box)
    remove_leftovers(box)
    recovery = None
    if installed_version(box) and not whole(saved_config(box)):
        recovery = recalled(box, serving)
        box.steps.say(recovery.said)
    config = recovery.config if recovery else saved_config(box)
    facts = kept_rule(box, facts, options, config)
    size = pool_size(pool_room(box, facts), options.pool_gib)
    facts = replace(facts, pool_choice=size)
    found, old = report(pool_room(box, facts)), installed_version(box)
    existing = installed_here(box) or owned_pool(box)
    preflight(found, existing, options.force)
    check_unpacked(box, release)
    if old and numbers(old) > numbers(release.version):
        raise Refused(
            f"{old} is installed, newer than {release.version}. "
            "A downgrade is a rollback: hostbox host upgrade --rollback"
        )
    upgrading = old and (unfinished(box) or numbers(old) < numbers(release.version))
    if upgrading and options.mem_mib:
        raise Refused(
            "an upgrade keeps the pool: upgrade without --pool-mem-mib, then run "
            "the installer again with it"
        )
    sized = (options.resize or bool(options.mem_mib)) and not upgrading
    now, pool = decided(config, pool_room(box, facts), recovery, sized, facts.dedicated)
    wall = None if upgrading else rerun_wall(box, facts, options, release, config)
    repo = wall and repository(facts, wall)
    if wall and not isinstance(wall, VirtualMachine):
        if refused := engine_refusal(facts, facts.docker_engine or bool(repo)):
            raise Refused(refused)
        check_proxy(release)
    if options.pool_gib and not upgrading:
        limited = facts.quota_mount or bool(pool_made(facts))
        print(f"Pool: {pool_description(pool, limited, found.pool)}.", flush=True)
    if wall and (why := unpackaged(box, facts, wall)):
        raise Refused(why)
    if repo and (why := foreign_repository(box, repo)):
        raise Refused(why)
    if repo or confirm and not (existing or facts.dedicated) and others(facts):
        vm, block = isinstance(wall, VirtualMachine), guests(facts)
        room = pool_room(box, facts)  # what an unfinished pool gives back is free
        room = replace(room, dirty_limits=options.dirty_limits)  # None: measured
        lines = listed(box, room, pool, vm, needed(box, facts, wall), block, repo)
        if not (confirm and confirm(lines)):  # a no to Docker's repository: as before
            raise Refused(repo and engine_refusal(facts, False) or "nothing is changed")
    asks = sized and old or recovery and (
        not recovery.memory or now != pool or recovery.differs
    )
    if resized and asks and not resized(now, pool):
        raise Refused("nothing is changed")
    text = written(config, pool) if recovery else ""
    if upgrading:
        return upgrade(box, release, facts, options=options, recovered=text)
    packages(box, facts, wall)  # first: a Docker that starts too old is refused
    first_id(box)
    if text:
        write(box, CONFIG, text)
    home = unpack(box, release)  # so a hostbox is here to remove the pool
    facts = make_pool(box, facts, pool, isinstance(wall, VirtualMachine))
    facts = dirty_choice(box, facts, options, config)  # on the pool, once confirmed
    add_user(box)
    point_link(box, release.version)
    link_for_sudo(box)
    install_id = identity(box, options.adopt)
    owner_token(box)
    reserve(box, guests(facts))
    names = allowed_hosts(config)
    changed = lay_down(box, rendered(box, pool, wall, facts, names))
    if box.expose and options.expose and not names:
        owed = owe(box, [CONFIG])
        box.expose(box.at(CONFIG))
        names = allowed_hosts(saved_config(box))
        changed = owed if names else changed
    add_base(box, home, release, wall)
    apply(box, changed, pool)
    facts = dirty_off(box, facts, options)
    url = f"https://{names[0]}" if names else None
    statement = said(wall, facts)["statement"]
    facts = replace(facts, runtime=saved_config(box).get("runtime", ""))
    on_disk(box)
    return Done(install_id, statement, url, tuple(changed), facts)


def check_stopped(box: Box, kept: str) -> None:
    pid = holder(box.at(PID_FILE))
    if pid is not None or box.asks("systemctl", "is-active", "--quiet", "hostboxd"):
        raise Failed(f"hostboxd (pid {pid}) still runs, so {kept}")


def stop_hostboxd(box: Box) -> None:
    box.run(("systemctl", "stop", "hostboxd"))
    check_stopped(box, "the database is untouched")


def checked(path: Path) -> str:
    """Read and write, so that closing removes the WAL the backup's header names."""
    with closing(sqlite3.connect(path)) as data:
        return data.execute("PRAGMA integrity_check").fetchone()[0]


def back_up(box: Box, database: Path, target: Path) -> None:
    """The backup is checked as the disk holds it, before its name is published."""
    target.parent.mkdir(mode=0o700, exist_ok=True)
    names = (*SETTINGS, POOL_UNIT)
    files = {name: read(box, name) for name in names if box.at(name).exists()}
    write(box, f"{BACKUPS}/.{target.stem}.json", json.dumps(files), mode=0o600)
    fresh = spare(target)
    try:
        with closing(sqlite3.connect(f"file:{database}?mode=rw", uri=True)) as old:
            with closing(sqlite3.connect(fresh)) as copy:
                old.backup(copy)
        durable.sync(fresh)
        if (found := checked(fresh)) != "ok":
            raise Failed(f"the backup failed its integrity check: {found}")
        os.rename(fresh, target)
    finally:
        fresh.unlink(missing_ok=True)
    durable.sync(target.parent)


def unfinished(box: Box) -> dict[str, str] | None:
    text = read(box, UPGRADING)
    return json.loads(text) if text else None


def left_unfinished(box: Box) -> dict[str, str] | None:
    """The upgrade a cut or a failure left half done, where this user may read it."""
    try:
        return unfinished(box)
    except (OSError, ValueError):
        return None


def unfinished_line(moving: dict[str, str] | None) -> str:
    done = moving and f"the upgrade from {moving['from']} to {moving['to']}"
    return f"{done} did not finish. {FINISH}" if done else ""


def upgrade_source(box: Box, release: Release) -> str:
    old, moving = installed_version(box), unfinished(box)
    if old is None:
        raise Refused("hostbox is not installed here; run the installer first")
    if moving and moving["to"] != release.version:
        raise Refused(f"the upgrade to {moving['to']} did not finish. {FINISH}")
    if moving:
        return moving["from"]
    if numbers(old) >= numbers(release.version):
        raise Refused(f"{old} is installed, and this release is {release.version}")
    return old


def check_upgrade(
    box: Box, release: Release, facts: HostFacts, options: Options, recovered: str = ""
) -> tuple[str, Wall]:
    check_host(box, options.adopt)
    check_owner(box)
    remove_leftovers(box)
    check_unpacked(box, release)
    old = upgrade_source(box, release)
    config = tomllib.loads(recovered) if recovered else saved_config(box)
    if box.at(CONFIG).exists() and not whole(config):
        raise Refused(
            f"{CONFIG} is torn: hostbox host install --from the "
            f"{release.version if unfinished(box) else old} release writes it again "
            "from what the host holds, then upgrade"
        )
    backed = unfinished(box) and (box.at(BACKUPS) / f"{old}.sqlite3").exists()
    for name in [] if backed else SETTINGS:
        if not box.at(name).exists() and not (recovered and name == CONFIG):
            raise Refused(
                f"{name} is missing, and a rollback to {old} needs it back. Run "
                f"hostbox host install --from the {old} release, then upgrade"
            )
    preflight(report(kept_rule(box, facts, options, config)), True, True)
    wall = kept_wall(box, facts, release, options, config)
    shared = not isinstance(wall, VirtualMachine)
    # Firecracker needs no engine: a hung one must not hold its upgrade.
    if shared and (
        refused := engine_refusal(facts, True)
        or engine_judged(box, facts.docker_version)
    ):
        raise Refused(refused)
    if shared:
        check_proxy(release)
    return old, wall


def named_templates(database: Path) -> set[tuple[str, str]]:
    columns = "SELECT template_id, template_version FROM"
    with snapshot(database) as data:
        found = data.execute(f"{columns} machines WHERE state <> 'deleted'").fetchall()
        tables = "SELECT 1 FROM sqlite_master WHERE name = 'snapshots'"
        if data.execute(tables).fetchone():
            found += data.execute(f"{columns} snapshots").fetchall()
    return set(found)


class Refusal(Exception):
    """The engine refused to remove an image, in its own words."""


def remove_template(box: Box, marker: Path) -> bool:
    """The engine refuses to remove an image by id while it has two tags."""
    name, version = marker.parent.name, marker.name
    tags, images = kept_before(box, name)
    if version in images:
        # The image stays, and so does each tag it had, but no tag this install gave it.
        # A load gives `latest` and the install the version: any other is the owner's.
        now = repo_tags(box, name)
        for tag in (version, "latest"):
            if now.get(tag) == version and tags.get(tag) != version:
                box.asks("docker", "rmi", f"hostbox-template-{name}:{tag}")
        return True
    if version not in tags:
        box.asks("docker", "rmi", f"hostbox-template-{name}:{version}")
    if box.asks("docker", "image", "inspect", version):
        try:
            box.run(("docker", "rmi", version))
        except Failed as why:
            said = str(why).split(" failed: ", 1)[-1]
            raise Refusal(said.removeprefix("Error response from daemon: ")) from why
        return True
    # No image only if the engine answered: one that did not has removed nothing.
    return box.asks("docker", "version")


def prune_templates(box: Box, *releases: Release) -> list[tuple[str, int | None]]:
    """The release before is kept for a rollback, and so are its templates."""
    keep, removed = named_templates(box.at(DATABASE)), []
    for release in releases:
        for name in release.templates:
            if version := loaded(box, release, name):
                keep.add((name, version))
    for marker in box.at(TEMPLATES).glob("*/[!.]*"):
        # Untagged, an image the engine held before may have no tag left, and go.
        before = marker.name in kept_before(box, marker.parent.name)[1]
        wanted = before or (marker.parent.name, marker.name) in keep
        try:
            if not wanted and remove_template(box, marker):
                remove(box, f"{TEMPLATES}/{marker.parent.name}/{marker.name}")
                removed.append((f"{marker.parent.name} {marker.name}", None))
        except Refusal as said:
            say_kept(box, marker, str(said), older_holders(box))
    return removed + prune_vm_files(box, keep, releases)


def say_kept(
    box: Box, marker: Path, said: str, holders: list[str], purge: bool = False,
    built_on: bool = False,
) -> None:  # fmt: skip
    """What the engine said, and a holder an older release made only where one is
    there: it names no install, and so may be another install's. An image built on
    it that no record names keeps it whatever its tags, so a purge names no rmi."""
    name, version = marker.parent.name, marker.name
    said = builds.plain(said).rstrip(".")
    holder = f"hostbox-hold-{name}-{version}"
    tags = builds.tags_of(engine(box), version)
    line = f"Kept {name} {version}: the engine refused to remove it: {said}."
    if holder in holders:
        line += (f" {holder} is a holder an older release made; if no other install "
                 f"on this engine needs it: docker rm {holder}.")  # fmt: skip
    elif "container" in said:
        line += f" What uses it: docker ps -a --filter ancestor={version}."
    if tags:
        line += f" It carries the tag{'s' * (len(tags) > 1)} {' '.join(tags)}."
    elif tags is None:
        line += f" hostbox {builds.UNREAD}, and names no command for it."
    mine = builds.ours(tags or []) if tags != [] else [version]  # never an owner's
    rmi = f" Once nothing needs it: docker rmi {' '.join(mine)}." if mine else ""
    if purge and built_on:
        rmi = (" An image built on it, which no record says this install made, stays, "
               "and keeps it as its parent, so removing its tag would not free it.")
    print(line + (rmi if purge else " The next upgrade tries again."), flush=True)


def built_on(box: Box, version: str, said: str, recorded: set[str]) -> bool:
    """Whether an image no record names stands on the version: the legacy builder
    names a parent, which the engine keeps whatever its tags, though it refuses the
    version for a holder first. Read only once the engine has refused it, by `index`,
    since `.Parent` fails the whole call on an image that has none, as a loaded one."""
    image, rows = builds.now(engine(box), version), ""
    try:
        if ids := box.run(("docker", "image", "ls", "-aq", "--no-trunc")).split():
            rows = box.run(("docker", "image", "inspect", "--format",
                            '{{.Id}} {{index . "Parent"}}', *ids))  # fmt: skip
    except Failed:
        return True  # not known, so no command that may not free it
    found = (row.split() for row in rows.splitlines())
    children = {pair[0] for pair in found if pair[1:] == [image]}
    refused = "dependent child images" in said and not recorded
    return bool(children - recorded) or refused


def older_holders(box: Box) -> list[str]:
    listing = ("docker", "ps", "-a", "--filter", "label=hostbox.hold", "--format",
               '{{.Names}}\t{{.Label "hostbox.install"}}')  # fmt: skip
    try:
        rows = (row.partition("\t") for row in box.run(listing).splitlines())
    except Failed:
        return []
    return sorted(n for n, _, owner in rows
                  if not owner and n.startswith("hostbox-hold-"))  # fmt: skip


def prune_vm_files(
    box: Box, keep: set[tuple[str, str]], releases: Sequence[Release]
) -> list[tuple[str, int]]:
    """A machine and a snapshot name the rootfs `<id>-<sha256>.ext4` as the runtime
    lists it, by its digest's first 12 characters. A kernel only a release names."""
    kernels = {PurePosixPath(kernel_place(box, r)).name for r in releases if r.vm}
    keep |= {("base", r.vm["rootfs"]["sha256"][:12]) for r in releases if r.vm}
    removed = []
    for path in sorted(box.at(TEMPLATES).glob("[!.]*")):
        template_id, _, digest = path.stem.rpartition("-")
        version = (template_id, digest[:12])
        if fnmatchcase(path.name, "vmlinux-*"):
            label, wanted = path.name, path.name in kernels
        elif fnmatchcase(path.name, "base-*.ext4"):
            label, wanted = " ".join(version), version in keep
        else:
            continue
        if not wanted:
            # The blocks the file took: a rootfs can be sparse. A kernel a running
            # guest's jail still links gives nothing back until that guest ends.
            found = path.stat()
            size = found.st_blocks * 512 if found.st_nlink == 1 else 0
            remove(box, f"{TEMPLATES}/{path.name}")
            removed.append((label, size))
    return removed


def say_removed(removed: Sequence[tuple[str, int | None]]) -> None:
    if not removed:
        return
    mib = [(name, size and round(size / 2**20)) for name, size in removed]
    each = ", ".join(name if n is None else f"{name} ({n} MiB)" for name, n in mib)
    back = sum(size or 0 for _, size in mib)
    tail = f" That gave back {back} MiB of the pool." if back else ""
    print(f"Removed what nothing names any more: {each}.{tail}", flush=True)


def agreeing(box: Box, config: dict) -> None:
    """The slice's unit, in the form the installed version wrote it, with the limits
    of a recovered config, so that a rollback gets back two that agree."""
    pool = saved_pool(config["pool"], config["limits"])
    unit = re.sub(
        r"^MemoryMax=\d+M$", f"MemoryMax={pool.slice_memory_max_mib}M",
        read(box, SLICE), flags=re.M,
    )  # fmt: skip
    cpus = f"AllowedCPUs=0-{pool.slice_cpus - 1}"
    write(box, SLICE, re.sub(r"^AllowedCPUs=\S+$", cpus, unit, flags=re.M))


def upgrade(
    box: Box,
    release: Release,
    facts: HostFacts,
    target: int = SCHEMA_VERSION,
    steps: Mapping[int, tuple[str, ...]] = MIGRATIONS,
    options: Options | None = None,
    recovered: str = "",
) -> Done:
    options = options or Options()
    old, wall = check_upgrade(box, release, facts, options, recovered)
    if recovered:  # before the backup, which a rollback writes back
        write(box, CONFIG, recovered)
        agreeing(box, tomllib.loads(recovered))
    facts = mount_pool(box, facts, isinstance(wall, VirtualMachine))
    facts = dirty_choice(box, facts, options)
    moving, backup = unfinished(box), box.at(BACKUPS) / f"{old}.sqlite3"
    resuming = moving is not None and backup.exists()
    home = unpack(box, release)
    if not moving:
        # One an upgrade before left, rolled back or failed: a rollback of this one
        # that found it would restore it.
        if backup.exists():
            remove(box, f"{BACKUPS}/{backup.name}")
            durable.sync(backup.parent)
        if saved_config(box).get("runtime") == "docker":
            builds.upgrading(box.at(DATA), old, release.version)
        write(box, UPGRADING, json.dumps({"from": old, "to": release.version}))
    try:
        add_base(box, home, release, wall)
        if isinstance(wall, SharedKernel):
            take_latest(box, release)
        reserve(box, guests(facts))
        stop_hostboxd(box)
        if isinstance(wall, SharedKernel):
            unhold(box)  # for the prune below, or the old version should this fail
    except (Failed, OSError, Refused):
        # The old version still runs, or will: it lists a base by `latest` and removes
        # one by id, which the engine refuses while the base holds a second tag.
        if not resuming:
            with suppress(Failed, OSError):
                tag_latest(box, Release.at(box.at(OPT) / old / "release"))
        if not moving:
            remove(box, UPGRADING)
        raise
    database = box.at(DATABASE)
    try:
        if not resuming:
            back_up(box, database, backup)
        ran = saved_config(box).get("runtime", "docker")
        migrate(database, target, steps, ran)
    except (sqlite3.Error, KeyError, OSError, Failed) as why:
        if resuming:
            raise Failed(f"{why}. {FINISH}") from why
        remove(box, UPGRADING)
        tag_latest(box, Release.at(box.at(OPT) / old / "release"))
        box.run(("systemctl", "start", "hostboxd"))
        raise Failed(f"the upgrade stopped, and {old} still runs: {why}") from why
    identity(box, options.adopt)
    point_link(box, release.version)
    link_for_sudo(box)
    config = saved_config(box)
    pool = replace(
        saved_pool(config["pool"], config["limits"]), dedicated=facts.dedicated
    )
    changed = lay_down(box, rendered(box, pool, wall, facts, allowed_hosts(config)))
    before = Release.at(box.at(OPT) / old / "release")
    say_removed(prune_templates(box, release, before))
    try:
        apply(box, changed, pool)
    except Failed as why:
        raise Failed(f"{why}. {FINISH}") from why
    facts = dirty_off(box, facts, options)
    remove_homes(box, old, release.version)
    remove(box, UPGRADING)
    on_disk(box)
    url = f"https://{names[0]}" if (names := allowed_hosts(config)) else None
    statement = said(wall, facts)["statement"]
    return Done(read(box, INSTALL_ID).strip(), statement, url, tuple(changed), facts)


def earlier_version(box: Box) -> str:
    current = installed_version(box)
    older = [
        home.name for home in homes(box)
        if numbers(home.name) < numbers(current)
    ] if current else []  # fmt: skip
    if not older:
        raise Refused("there is no earlier version to go back to")
    return max(older, key=numbers)


def rollback(box: Box, confirm: Callable[[list[str]], bool] | None = None) -> str:
    check_places(box)
    remove_leftovers(box)
    moving = unfinished(box)
    previous = moving["from"] if moving else earlier_version(box)
    if box.at(OPT) / previous not in homes(box):
        raise Refused(f"no hostbox version at {box.at(OPT) / previous}")
    check_home(box.at(OPT) / previous)
    backup, database = box.at(BACKUPS) / f"{previous}.sqlite3", box.at(DATABASE)
    # An upgrade killed before its backup had changed no row and no generated file.
    backed = backup.exists()
    if not (backed or moving):
        raise Refused(f"no backup at {backup}")
    current = installed_version(box)
    saved = read(box, f"{BACKUPS}/.{previous}.json") if backed else ""
    files = json.loads(saved or "{}")
    found = undo.read(database, backup) if backed else undo.Undone()
    lines = undo.notice(previous, found)
    if confirm and lines and not confirm(lines):
        raise Refused("nothing is changed")
    # Between a crash and its next start systemd says activating, not active, and
    # the stop below cancels that start, so a refusal must bring it back.
    state = box.run(("systemctl", "show", "-p", "ActiveState", "--value", "hostboxd"))
    running = state.strip() in ("active", "activating", "reloading")
    stop_hostboxd(box)
    with ExitStack() as stopped:
        fd = guard_restart(box, stopped)
        found = undo.read(database, backup) if backed else found
        more = undo.since(lines, found, previous) if confirm else []
        if confirm and more and not confirm(more):
            stopped.close()
            if running:
                box.run(("systemctl", "start", "hostboxd"))
            kept = "runs again" if running else "stays stopped"
            raise Refused(f"nothing is changed, and hostboxd {kept} as it was")
        retire_identity(box, fd)
        made: set[str] | str = set()
        if saved_config(box).get("runtime") == "docker":
            made = builds.since(box.at(DATA), previous, current)
            unhold(box)  # a release that knows no holders cannot remove a held version
            if not proves_execs(box.at(OPT) / previous):  # nor prove the kept exec ids
                remove_tree(box, EXECS)
        if not moving:
            write(box, UPGRADING, json.dumps({"from": previous, "to": current}))
        if backed:
            undo.carry(backup, found.revoked)
            restore(box, backup, database)
        changed = lay_down(box, files) if files else unapplied(box)
        config = saved_config(box)
        try:
            settle(box, changed, saved_pool(config["pool"], config["limits"]))
            remove(box, APPLYING)
            # Before the link: a rollback killed here is finished by the old version,
            # which knows nothing of these tags.
            tag_latest(box, Release.at(box.at(OPT) / previous / "release"))
            point_link(box, previous)
            stopped.close()
            start(box, changed)
        except Failed as why:
            raise Failed(f"{why}. {FINISH}") from why
    remove(box, UPGRADING)
    on_disk(box)
    for line in undo.left(found):
        print(line)
    if config.get("runtime") == "docker":
        for line in builds.kept_since(box.at(DATA), engine(box), current, previous,
                                      made, box.at(OPT) / previous):  # fmt: skip
            print(line)
    return previous


def restore(box: Box, backup: Path, database: Path) -> None:
    """The last connection to close folds the WAL in and removes it, so none is left
    to pair with the backup. The copy is on disk before its name is."""
    with suppress(sqlite3.Error), closing(sqlite3.connect(database)) as data:
        data.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    for suffix in ("-wal", "-shm"):
        remove(box, f"{DATABASE}{suffix}")
    durable.sync(database.parent)
    with backup.open("rb") as found:
        durable.publish(database, lambda copy: shutil.copyfileobj(found, copy))


def take_latest(box: Box, release: Release) -> None:
    """A rollback gave `latest` back to the release before, and an upgrade to a release
    still held loads nothing. Each version there keeps a tag of its own first, since
    one with no tag is not listed, and on the containerd image store is gone."""
    for name in release.templates:
        # A release may carry a template this host never loaded.
        if version := loaded(box, release, name):
            keep_tags(box, name)
            box.run(("docker", "tag", version, f"hostbox-template-{name}:latest"))


def tag_latest(box: Box, release: Release) -> None:
    """On Docker an old version lists only images tagged `latest` as templates, and
    removes one by its id, which the engine refuses while it has a second tag. On
    Firecracker it boots the newest kernel and root, by mtime."""
    for name in release.templates:
        if version := loaded(box, release, name):
            repo = f"hostbox-template-{name}"
            box.run(("docker", "tag", version, f"{repo}:latest"))
            box.asks("docker", "rmi", f"{repo}:{version}")
    make_newest(box, release)


def loaded(box: Box, release: Release, name: str) -> str | None:
    """The version of a release's template this host loaded, as its engine names it."""
    if not any(box.at(f"{TEMPLATES}/{name}").glob("[!.]*")):
        return None
    version = release.engine_version(name, box.run)
    return version if box.at(f"{TEMPLATES}/{name}/{version}").exists() else None


def uninstall(
    box: Box,
    stop_machines: Callable[[], None],
    hostname: str,
    purge: bool = False,
    confirm: str | None = None,
) -> list[str]:
    if purge and confirm != hostname:
        raise Refused(
            "--purge deletes every disk, so it needs the host's name: run it again "
            f"with --confirm {hostname}; nothing is changed"
        )
    with saying("nothing is changed"):
        check_host(box)
    if purge:
        check_stack(box)
        mount_to_purge(box)
        with saying("nothing is removed"):  # though the pool may be mounted now
            check_host(box)  # what it mounted is proved as what was mounted before
        check_schema(box, SCHEMA_VERSION)
    install_id = read(box, INSTALL_ID).strip()
    install_id = provisional(box) and database_id(box.at(DATABASE)) or install_id
    label = f"label={INSTALL_LABEL}={install_id}"
    if purge and not install_id and installed_here(box):
        raise Refused(
            "no install id here, so nothing says which Docker objects are this "
            "install's: hostbox host uninstall without --purge removes the rest and "
            "keeps the data; nothing is removed"
        )
    if not (installed_here(box) or begun(box)):
        left = "nothing is removed" if purge else "nothing is changed"  # it may mount
        raise Refused(f"hostbox is not installed here, so {left}")
    if purge and (runs := builds.living(box.at(DATA))):
        said = "wait for it or stop it, then run this again; nothing is removed"
        raise Refused(f"a template build is running ({', '.join(runs)}): {said}")
    config, service = saved_config(box), box.at(SERVICE).exists()
    limits = read(box, SYSCTL) if box.at(SYSCTL).exists() else None
    stop_machines()
    if service:
        box.asks("systemctl", "stop", "hostboxd")
    check_stopped(box, "nothing is removed")
    if service:
        box.asks("systemctl", "disable", "hostboxd")
    # Only now: a running hostboxd starts a needed holder again, and the engine at
    # its restart starts one with `unless-stopped` that no `docker stop` stopped.
    docker = bool(install_id) and box.asks("docker", "version")
    if install_id and docker:
        stop_containers(box, label)
    if box.at(SLICE).exists():
        box.asks("systemctl", "stop", GUESTS)
    if purge:
        try_unmount(box)
    unbind_netns(box)
    if box.at(FIREWALL_PATH).exists():
        box.asks("nft", "delete", "table", "inet", "hostbox")
    if allowed_hosts(config):
        ports = serving(box)
        for port in ports:
            box.asks("tailscale", "serve", f"--https={port}", "--set-path=/", "off")
        if not ports:
            print("No Tailscale entry reaches hostboxd, so none is turned off.")
    for path in (*UNITS, FIREWALL_PATH, SYSCTL, UPGRADING, APPLYING, LINK, NEW_LINK):
        remove(box, path)
    unlink_for_sudo(box)
    unpin(box)
    remove_temporaries(box)
    box.asks("systemctl", "daemon-reload")
    remove_homes(box)
    if box.at(OPT).exists():
        box.at(OPT).rmdir()
    # The file goes, so the next boot runs without them: they go now, as asked.
    mine = dirty.sets(limits or "")  # with none in the file, what runs is the owner's
    if said := dirty.put_back(box.run, limits, dirty.running(box.root), asked=mine):
        print(said)
    if purge and not docker and config.get("runtime") == "docker":
        print("Docker does not answer, so no container, volume, or image is removed.")
    if purge:
        purge_data(box, label, docker, config.get("runtime") == "firecracker")
        return []
    kept = (DATA, CONFIG_DIR, POOL_IMAGE)
    return [str(box.at(path)) for path in kept if box.at(path).exists()]


def unbind_netns(box: Box) -> None:
    """The mount of /run/netns that hostbox's first namespace of this boot made goes
    once no namespace is named there. Another tool's namespace keeps it, as does one
    named since the look, whose own mount makes the unmount fail. The record stays
    while the mount does, for a later purge on this boot."""
    marker = box.at(DATA) / net.NETNS_RECORD
    if not marker.is_file():
        return
    this_boot = read(box, "/proc/sys/kernel/random/boot_id").strip()
    folder, mounts = box.at(net.NETNS_FOLDER), read(box, MOUNTS)
    ours = this_boot and marker.read_text().strip() == this_boot and folder.is_dir()
    if not (ours and net.self_bound(mounts)):
        marker.unlink()
    elif not any(folder.iterdir()):
        try:
            box.run(("umount", net.NETNS_FOLDER))
            marker.unlink()
        except Failed as failed:
            print(f"{net.NETNS_FOLDER} stays mounted, which a reboot ends: {failed}")


LEFT = (POOL_IMAGE, FRESH, DATA, POOL_UNIT, SERVICE, SLICE, SYSCTL, OPT, LINK)


def begun(box: Box) -> list[Path]:
    """What a first install writes first, and what a kill writing it leaves."""
    made = [box.at(path) for path in (PROVISIONAL, INSTALL_ID)]
    return [path for path in (*made, *map(temporary, made)) if lexists(path)]


def part_way(box: Box, hostname: str) -> list[str]:
    """What a first install that stopped says last. Until a hostbox is unpacked to
    remove the rest, the run made only its id and the unpack, and removes them."""
    if not begun(box):
        return []
    tools = [home / "bin/hostbox" for home in homes(box) if unpacked(home)]
    if not tools:
        with suppress(OSError):  # what stays is said below
            remove_homes(box)
            if lexists(box.at(OPT)):
                box.at(OPT).rmdir()
            if not (lexists(box.at(OPT)) or unmarked(box)):
                remove_temporaries(box)
                remove(box, PROVISIONAL)
                remove(box, INSTALL_ID)
                box.at(CONFIG_DIR).rmdir()  # unless it holds what is not this run's
        made = [*unmarked(box), *filter(lexists, [box.at(OPT)]), *begun(box)]
        said = "The install stopped before it unpacked hostbox"
        if not made:
            return [f"{said}: removed what it made."]
        return [
            f"{said}, and left {', '.join(map(str, made))}.",
            "Running the installer again carries on from here.",
        ]
    made = ", ".join(place for place in (*LEFT, CONFIG_DIR) if lexists(box.at(place)))
    tool = f"/{tools[0].relative_to(box.root)}"
    found = database_id(box.at(DATABASE)) not in (None, read(box, INSTALL_ID).strip())
    kept = f", and keep the data it found in {DATA}" if found else ""
    purge = "" if found else f" --purge --confirm {hostname}"
    return [
        f"The install stopped part way, and left {made}.",
        "Running the installer again carries on from here.",
        f"To remove what it made{kept}: sudo {tool} host uninstall{purge}",
    ]


def serving(box: Box) -> list[str]:
    try:
        said = json.loads(box.run(("tailscale", "serve", "status", "--json")))
        found = [
            place.rpartition(":")[2]
            for place, site in said.get("Web", {}).items()
            if site["Handlers"].get("/", {}).get("Proxy") == f"http://127.0.0.1:{PORT}"
        ]
        return [port for port in found if said["TCP"][port].get("HTTPS")]
    except (Failed, ValueError, AttributeError, KeyError):
        return []


def stop_containers(box: Box, label: str) -> None:
    try:
        running = box.run(("docker", "ps", "-q", "--filter", label)).split()
    except Failed:
        return
    if running:
        box.run(("docker", "stop", *running))


def purge_data(box: Box, label: str, docker: bool, vm: bool = False) -> None:
    """On Firecracker the engine is another's but for what a `template build` made,
    which the install's records name, so it names no other image and no holder."""
    listing = (
        (("ps", "-aq"), ("rm", "-f", "-v")),
        (("volume",), ()),
        (("network", "ls", "-q"), ("network", "rm")),
        (("image", "ls", "-q"), ("rmi",)),
    )
    last: list[str] = []
    for find, deleting in listing if docker else ():
        if find == ("volume",):
            last = volumes.purge(box, label)
        elif found := box.run(("docker", *find, "--filter", label)).split():
            box.run(("docker", *deleting, *found))
    made, older = {}, older_holders(box) if docker and not vm else []
    if docker:
        unhold(box)
        made = unbuilt(box)
    # A load recorded and killed before its marker is this install's too.
    loaded = set(box.at(TEMPLATES).glob("*/[!.]*")) if docker else set()
    for name, seen in found_before(box).items() if docker else ():
        loaded |= {
            box.at(f"{TEMPLATES}/{name}/{version}") for version in seen["images"]
        }
        for tag, image in seen["tags"].items():
            if box.asks("docker", "image", "inspect", image):
                box.asks("docker", "tag", image, f"hostbox-template-{name}:{tag}")
            else:
                said = f"named {image} before the install, which is gone"
                print(f"hostbox-template-{name}:{tag} {said}, so it goes too.")
    kept = set()
    for marker in sorted(loaded):
        try:
            remove_template(box, marker)
        except Refusal as said:
            child = built_on(box, marker.name, str(said), set(made))
            say_kept(box, marker, str(said), older, purge=True, built_on=child)
            kept.add(builds.now(engine(box), marker.name))
    if docker and not vm:  # each recorded one that stays is named already
        named = builds.held(box.at(DATA) / "images.json")
        named = named.get("images") if isinstance(named, dict) else ()
        before = labelled_before(box)
        for line in builds.labelled(engine(box), set(named or ()) | kept, before):
            print(line)
    if older:
        print(f"Holders an older release made stay, since they name no install and "
              f"another install on this engine may need them: {', '.join(older)}. "
              "They keep only their images; if no other install needs them: "
              f"docker rm {' '.join(older)}")  # fmt: skip
    for line in builds.staying(engine(box), made, box.at(DATA)):  # none without engine
        print(line)
    remove_pool(box)
    for place in (DATA, CONFIG_DIR, RUN):
        remove_tree(box, place)
    for line in last:
        print(line)


def unbuilt(box: Box) -> dict[str, str]:
    """Before the templates: the engine keeps an image a container uses."""
    def gone(*argv: str) -> bool:
        try:
            box.run(("docker", *argv))
        except Failed as why:
            return "No such" in str(why)
        return True

    for run in builds.sweep(box.at(DATA), gone):
        print(f"A template build is running ({run}), so what it makes is left.")
    for line in builds.unbuild(box.at(DATA), engine(box)):
        print(line)
    return builds.unmade(box.at(DATA), engine(box))


def engine(box: Box) -> Callable[..., str]:
    return lambda *argv: box.run(("docker", *argv))


def status(box: Box) -> dict | None:
    version, config = installed_version(box), saved_config(box)
    if version is None:
        return None
    running = box.asks("systemctl", "is-active", "--quiet", "hostboxd")
    return {
        "version": version,
        "installId": read(box, INSTALL_ID).strip(),
        "runtime": config.get("runtime"),
        "pool": config.get("pool", {}),
        "hostboxd": running,
        "why": "" if running else why_down(box.run, os.geteuid() == 0),
        "isolation": config.get("isolation", {}).get("statement", ""),
        "upgrading": left_unfinished(box),
        "debianSnapshot": debian.snapshot(box),
    }


def disks_limited(config: dict) -> bool:
    # A Firecracker disk is a fixed-size file; Docker limits one only on the disk pool.
    return config.get("runtime") == "firecracker" or bool(config.get("disk_pool"))


def saved_pool_line(box: Box, facts: HostFacts) -> str:
    try:
        config = saved_config(box)
        fresh = report(pool_room(box, kept_rule(box, facts, Options()))).pool
        return pool_description(
            saved_pool(config["pool"], config["limits"]), disks_limited(config), fresh
        )
    except (KeyError, OSError):  # No install, or a config this user may not read.
        return "not in the config"


def pool_memory(
    box: Box, facts: HostFacts, held: Callable[[], int | None]
) -> checks.PoolMemory | None:
    """hostboxd is asked what machines hold only when the whole budget does not fit."""
    try:
        budget = saved_config(box)["pool"]["mem_budget_mib"]
    except (KeyError, OSError):  # No install, or a config this user may not read.
        return None
    if facts.mem_total_mib is None or facts.mem_available_mib is None:
        return None
    facts = kept_rule(box, facts, Options())
    whole = checks.fits_now(budget, None, facts)
    if not whole.short_mib or facts.hostboxd:
        return whole
    return checks.fits_now(budget, held(), facts)


def resize_notes(facts: HostFacts, fresh: Pool, reserved: int | None) -> list[str]:
    """What a new budget counts, and what running machines reserve beyond it."""
    used, notes = facts.guests_mib, []
    if used is None:
        notes.append(
            "hostbox could not read what machines use now from "
            f"/sys/fs/cgroup/{GUESTS}, so the new budget counts it as taken."
        )
    elif used:
        notes.append(f"The new budget counts the {used} MiB machines use now.")
    if reserved is None:
        notes.append("hostboxd did not say what running machines reserve.")
    elif reserved > fresh.mem_budget_mib:
        notes.append(
            f"Running machines reserve {reserved} MiB, more than the new "
            f"{fresh.mem_budget_mib} MiB. They keep running, and no machine starts "
            f"until they reserve less; past {fresh.slice_memory_max_mib} MiB between "
            "them, the kernel ends processes in them."
        )
    said = taken_from_others(facts, fresh)
    return [*notes, said] if said else notes


def resize(box: Box, facts: HostFacts, confirmed: Callable[[Pool, Pool], bool]) -> bool:
    check_host(box)
    config = saved_config(box)
    if not config:
        raise Refused("hostbox is not installed here; run the installer first")
    old = saved_pool(config["pool"], config["limits"])
    facts = kept_rule(box, facts, Options())
    found = report(pool_room(box, facts))
    fresh = pool_for(config, found, True)
    if not confirmed(old, fresh):
        return False
    installed = Release.at(box.at(OPT) / str(installed_version(box)) / "release")
    wall = kept_wall(box, facts, installed, Options())
    facts = mount_pool(box, facts, isinstance(wall, VirtualMachine))
    changed = lay_down(box, rendered(box, fresh, wall, facts, allowed_hosts(config)))
    apply(box, changed, fresh)
    return True


def add_named_template(box: Box, template_id: str, named: str = "") -> None:
    check_host(box)
    version = installed_version(box)
    if version is None:
        raise Refused("hostbox is not installed here; run the installer first")
    home = box.at(OPT) / version
    add_template(box, home, Release.at(home / "release"), template_id, named)


def connect_lines(
    url: str | None, user: str, address: str, terminal: bool, pair: Callable[[], str]
) -> str:
    if url is None:
        return f"hostbox connect ssh://{user}@{address}\n{THEN_THERE}\n{EXPOSE_LATER}"
    if terminal:
        return f"hostbox connect {url} --pair {pair()}\n{THEN_HERE}"
    return f"hostbox connect {url}\n{PAIR_LATER}\n{THEN_HERE}"
