import json
import os
import secrets
import shutil
import sqlite3
import tomllib
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import closing, suppress
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

from hostbox import durable
from hostbox.host import boot, checks, self_test, undo
from hostbox.host.box import Box, Failed, fits, read
from hostbox.host.changes import listed, others, taken_from_others
from hostbox.host.checks import WAVED_WHEN_INSTALLED, Report, Verdict, pool_made, report
from hostbox.host.disk import (
    make_pool,
    mount_pool,
    owned_pool,
    pool_room,
    pool_unit,
    remove_pool,
)
from hostbox.host.down import why_down
from hostbox.host.own import (
    APPLYING,
    BACKUPS,
    CONFIG,
    CONFIG_DIR,
    DATA,
    DATABASE,
    INSTALL_ID,
    LINK,
    NEW_LINK,
    OPT,
    POOL_UNIT,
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
    check_places,
    database_id,
    homes,
    installed_here,
    installed_version,
    remove,
    remove_homes,
    remove_leftovers,
    remove_temporaries,
    remove_tree,
    spare,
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
    isolation,
    pick_runtime,
    pool_description,
    pool_image_gib,
    saved_pool,
)
from hostbox.host.probe import PORT, HostFacts, chosen_mem
from hostbox.host.recall import recalled, whole
from hostbox.host.release import (
    Release,
    add_template,
    add_vm,
    check_unpacked,
    found_before,
    keep_tags,
    kept_before,
    numbers,
    point_link,
    repo_tags,
    unhold,
    unpack,
)
from hostbox.host.uids import chosen, reserve
from hostbox.host.units import FIREWALL_PATH, render_units
from hostbox.host.units import GUEST_SLICE as GUESTS
from hostbox.lock import holder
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
PAIR_LATER = 'run "sudo hostbox pair" on the host for a code'
THEN = "then: hostbox token create laptop"
THEN_HERE = "then, on this host: sudo hostbox token create laptop"


@dataclass(frozen=True)
class Options:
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


@dataclass(frozen=True)
class Done:
    install_id: str
    statement: str
    url: str | None
    changed: tuple[str, ...]
    facts: HostFacts


def reading(path: Path) -> closing[sqlite3.Connection]:
    return closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True))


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


def kept_wall(box: Box, facts: HostFacts, release: Release, options: Options) -> Wall:
    """An upgrade, a resize, and a rerun with machines keep the host's runtime."""
    if saved_config(box).get("runtime") == "firecracker":
        if not release.vm or options.runtime == "docker":
            why = NO_VM[0] if not release.vm else "an upgrade keeps its machines there"
            raise Refused(f"this host runs Firecracker, and {why}")
        return VirtualMachine()
    if options.require_vm or options.runtime == "firecracker":
        raise Refused("an upgrade keeps this host on Docker, its runtime")
    if options.runtime == "docker" or facts.kvm_failed or not release.vm:
        return wall_for(facts, options, release)
    return SharedKernel(*KEPT)


def rerun_wall(box: Box, facts: HostFacts, options: Options, release: Release) -> Wall:
    """A rerun keeps Firecracker unless the owner asks for Docker, and any runtime while
    a machine would be left on it. Only a Docker host with no machines picks again."""
    runtime = saved_config(box).get("runtime")
    sql = "SELECT state FROM machines WHERE state <> 'deleted' LIMIT 1"
    machines = runtime and database_id(box.at(DATABASE), sql)
    if runtime == "firecracker" and (machines or options.runtime != "docker"):
        wall = kept_wall(box, facts, release, options)
        if why := boot.failure(release):
            stays = "this host runs Firecracker, and the test microVM failed"
            raise Refused(f"{stays}: {why}")
        return wall
    if machines:
        return kept_wall(box, facts, release, options)
    return wall_for(facts, options, release)


def add_base(box: Box, home: Path, release: Release, wall: Wall) -> None:
    with box.steps("loading the base image"):
        if isinstance(wall, VirtualMachine):
            add_vm(box, home, release)
        else:
            add_template(box, home, release, "base")


def needed(box: Box, facts: HostFacts, wall: Wall) -> list[str]:
    wanted, amazon = [], facts.distribution.startswith("amzn")
    vm = isinstance(wall, VirtualMachine)
    engine = vm or bool(facts.docker_version) or box.asks("docker", "--version")
    if not engine:
        wanted.append("docker" if amazon else "docker.io")
    if not box.asks("nft", "--version"):
        wanted.append("nftables")
    if not box.asks("xfs_quota", "-V"):
        wanted.append("xfsprogs")
    return wanted


def packages(box: Box, facts: HostFacts, wall: Wall) -> None:
    wanted, amazon = needed(box, facts, wall), facts.distribution.startswith("amzn")
    vm = isinstance(wall, VirtualMachine)
    if wanted:
        box.steps.say(f"not installed: {', '.join(wanted)}")
    if wanted and amazon:
        with box.steps(f"installing {', '.join(wanted)}"):
            box.run(("dnf", "install", "-y", *wanted))
    elif wanted:
        with box.steps("fetching the package lists"):
            box.run(("apt-get", "update"))
        with box.steps(f"installing {', '.join(wanted)}"):
            box.run(("apt-get", "install", "-y", *wanted))
    if not facts.docker_version and not vm:
        with box.steps("starting Docker"):
            box.run(("systemctl", "enable", "--now", "docker"))


def add_user(box: Box) -> None:
    if not box.asks("getent", "passwd", "hostbox"):
        shell = "/usr/sbin/nologin"
        box.run(("useradd", "--system", "--user-group", "--shell", shell, "hostbox"))


def identity(box: Box, adopted: bool) -> str:
    database = box.at(DATABASE)
    install_id = read(box, INSTALL_ID).strip()
    if database.exists() and (adopted or not install_id):
        if (found := database_id(database)) not in (None, install_id):
            self_test.adopting(box)
        install_id = found
    install_id = install_id or str(uuid.uuid4())
    write(box, INSTALL_ID, f"{install_id}\n")
    if not database.exists():
        seed(database, install_id)
    return install_id


def owner_token(box: Box) -> None:
    token = read(box, TOKEN) or f"hbo_{secrets.token_urlsafe(32)}"
    write(box, TOKEN, token, 0o640, "hostbox")
    os.chown(box.at(CONFIG_DIR), os.geteuid(), box.gid("hostbox"))
    box.at(CONFIG_DIR).chmod(0o750)


def rendered(
    pool: Pool, wall: Wall, facts: HostFacts, names: Sequence[str]
) -> dict[str, str]:
    files = render_units(pool, wall, facts.quota_mount, facts.dirty_limits)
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


def kept_rule(box: Box, facts: HostFacts, options: Options) -> HostFacts:
    """What an install is, dedicated, its guests' uids, and the dirty limits, every
    later run keeps."""
    config = saved_config(box)
    kept = config.get("pool", {}).get("dedicated") is True
    uids = facts.guest_uids
    if config.get("runtime") or "guests" in config:
        uids = configured(config)
    dedicated = facts.dedicated or options.dedicated or kept
    dirty = options.dirty_limits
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


def unapplied(box: Box) -> list[str]:
    text = read(box, APPLYING)
    return json.loads(text) if text else []


def owe(box: Box, paths: Sequence[str]) -> list[str]:
    owed = list(dict.fromkeys([*unapplied(box), *paths]))
    write(box, APPLYING, json.dumps(owed))
    return owed


def lay_down(box: Box, files: dict[str, str]) -> list[str]:
    files = pool_unit(box, 'runtime = "firecracker"' in files.get(CONFIG, "")) | files
    stale = [path for path, text in files.items() if not fits(box.at(path), text)]
    changed = owe(box, stale) if stale else unapplied(box)
    for path in stale:
        write(box, path, files[path])
    return changed


def apply(box: Box, changed: Sequence[str], pool: Pool) -> None:
    settle(box, changed, pool)
    start(box, changed)


def settle(box: Box, changed: Sequence[str], pool: Pool) -> None:
    if {*UNITS, POOL_UNIT} & set(changed):
        box.run(("systemctl", "daemon-reload"))
    if SLICE in changed and box.asks("systemctl", "is-active", "--quiet", GUESTS):
        box.run((
            "systemctl", "set-property", "--runtime", GUESTS,
            f"MemoryMax={pool.slice_memory_max_mib}M",
            f"AllowedCPUs=0-{pool.slice_cpus - 1}",
        ))  # fmt: skip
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
    asked as `hostbox host resize` asks, when a rerun sizes the pool again."""
    options = options or Options()
    check_host(box, options.adopt)
    remove_leftovers(box)
    if installed_version(box) and not whole(saved_config(box)):
        text, line = recalled(box, serving)
        write(box, CONFIG, text)
        box.steps.say(line)
    facts = kept_rule(box, facts, options)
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
    if old and (unfinished(box) or numbers(old) < numbers(release.version)):
        if options.mem_mib:
            raise Refused(
                "an upgrade keeps the pool: upgrade without --pool-mem-mib, then run "
                "the installer again with it"
            )
        return upgrade(box, release, facts, options=options)
    wall = rerun_wall(box, facts, options, release)
    config = saved_config(box)
    sized = options.resize or bool(options.mem_mib)
    pool = replace(pool_for(config, found, sized), dedicated=facts.dedicated)
    if options.pool_gib:
        limited = facts.quota_mount or bool(pool_made(facts))
        print(f"Pool: {pool_description(pool, limited, found.pool)}.", flush=True)
    if confirm and not (existing or facts.dedicated) and others(facts):
        vm, block = isinstance(wall, VirtualMachine), guests(facts)
        room = pool_room(box, facts)  # what an unfinished pool gives back is free
        lines = listed(box, room, pool, vm, needed(box, facts, wall), block)
        if not confirm(lines):
            raise Refused("nothing is changed")
    if resized and sized and "pool" in config and "limits" in config:
        if not resized(saved_pool(config["pool"], config["limits"]), pool):
            raise Refused("nothing is changed")
    packages(box, facts, wall)
    facts = make_pool(box, facts, pool, isinstance(wall, VirtualMachine))
    add_user(box)
    home = unpack(box, release)
    point_link(box, release.version)
    install_id = identity(box, options.adopt)
    owner_token(box)
    reserve(box, guests(facts))
    names = allowed_hosts(config)
    changed = lay_down(box, rendered(pool, wall, facts, names))
    if box.expose and options.expose and not names:
        owed = owe(box, [CONFIG])
        box.expose(box.at(CONFIG))
        names = allowed_hosts(saved_config(box))
        changed = owed if names else changed
    add_base(box, home, release, wall)
    apply(box, changed, pool)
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
    box: Box, release: Release, facts: HostFacts, options: Options
) -> tuple[str, Wall]:
    check_host(box, options.adopt)
    remove_leftovers(box)
    check_unpacked(box, release)
    old = upgrade_source(box, release)
    if box.at(CONFIG).exists() and not whole(saved_config(box)):
        raise Refused(
            f"{CONFIG} is torn: hostbox host install --from the "
            f"{release.version if unfinished(box) else old} release writes it again "
            "from what the host holds, then upgrade"
        )
    for name in [] if unfinished(box) else SETTINGS:
        if not box.at(name).exists():
            raise Refused(
                f"{name} is missing, and a rollback to {old} needs it back. Run "
                f"hostbox host install --from the {old} release, then upgrade"
            )
    preflight(report(kept_rule(box, facts, options)), True, True)
    return old, kept_wall(box, facts, release, options)


def named_templates(database: Path) -> set[tuple[str, str]]:
    columns = "SELECT template_id, template_version FROM"
    with reading(database) as data:
        found = data.execute(f"{columns} machines WHERE state <> 'deleted'").fetchall()
        tables = "SELECT 1 FROM sqlite_master WHERE name = 'snapshots'"
        if data.execute(tables).fetchone():
            found += data.execute(f"{columns} snapshots").fetchall()
    return set(found)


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
        return box.asks("docker", "rmi", version)
    # No image only if the engine answered: one that did not has removed nothing.
    return box.asks("docker", "version")


def prune_templates(box: Box, *releases: Release) -> list[tuple[str, int | None]]:
    """The release before is kept for a rollback, and so are its templates."""
    keep, removed = named_templates(box.at(DATABASE)), []
    for release in releases:
        keep |= {(name, entry["version"]) for name, entry in release.templates.items()}
    for marker in box.at(TEMPLATES).glob("*/[!.]*"):
        # Untagged, an image the engine held before may have no tag left, and go.
        before = marker.name in kept_before(box, marker.parent.name)[1]
        wanted = before or (marker.parent.name, marker.name) in keep
        if not wanted and remove_template(box, marker):
            remove(box, f"{TEMPLATES}/{marker.parent.name}/{marker.name}")
            removed.append((f"{marker.parent.name} {marker.name}", None))
    return removed + prune_vm_files(box, keep, releases)


def prune_vm_files(
    box: Box, keep: set[tuple[str, str]], releases: Sequence[Release]
) -> list[tuple[str, int]]:
    """A machine and a snapshot name the rootfs `<id>-<sha256>.ext4` as the runtime
    lists it, by its digest's first 12 characters. A kernel only a release names."""
    kernels = {PurePosixPath(r.vm["kernel"]["file"]).name for r in releases if r.vm}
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


def upgrade(
    box: Box,
    release: Release,
    facts: HostFacts,
    target: int = SCHEMA_VERSION,
    steps: Mapping[int, tuple[str, ...]] = MIGRATIONS,
    options: Options | None = None,
) -> Done:
    options = options or Options()
    old, wall = check_upgrade(box, release, facts, options)
    facts = kept_rule(box, facts, options)
    facts = mount_pool(box, facts, isinstance(wall, VirtualMachine))
    resuming = unfinished(box) is not None
    home = unpack(box, release)
    try:
        add_base(box, home, release, wall)
        if isinstance(wall, SharedKernel):
            take_latest(box, release)
        reserve(box, guests(facts))
        stop_hostboxd(box)
        if isinstance(wall, SharedKernel):
            unhold(box)  # for the prune below, or the old version should this fail
    except (Failed, OSError):
        # The old version still runs, or will: it lists a base by `latest` and removes
        # one by id, which the engine refuses while the base holds a second tag.
        if isinstance(wall, SharedKernel) and not resuming:
            with suppress(Failed, OSError):
                tag_latest(box, Release.at(box.at(OPT) / old / "release"))
        raise
    database = box.at(DATABASE)
    try:
        if not resuming:
            back_up(box, database, box.at(BACKUPS) / f"{old}.sqlite3")
            write(box, UPGRADING, json.dumps({"from": old, "to": release.version}))
        ran = saved_config(box).get("runtime", "docker")
        migrate(database, target, steps, ran)
    except (sqlite3.Error, KeyError, OSError, Failed) as why:
        if resuming:
            raise Failed(f"{why}. {FINISH}") from why
        remove(box, UPGRADING)
        if isinstance(wall, SharedKernel):
            tag_latest(box, Release.at(box.at(OPT) / old / "release"))
        box.run(("systemctl", "start", "hostboxd"))
        raise Failed(f"the upgrade stopped, and {old} still runs: {why}") from why
    identity(box, options.adopt)
    point_link(box, release.version)
    config = saved_config(box)
    pool = replace(
        saved_pool(config["pool"], config["limits"]), dedicated=facts.dedicated
    )
    changed = lay_down(box, rendered(pool, wall, facts, allowed_hosts(config)))
    before = Release.at(box.at(OPT) / old / "release")
    say_removed(prune_templates(box, release, before))
    try:
        apply(box, changed, pool)
    except Failed as why:
        raise Failed(f"{why}. {FINISH}") from why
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
    if not backup.exists():
        raise Refused(f"no backup at {backup}")
    current = installed_version(box)
    files = json.loads(read(box, f"{BACKUPS}/.{previous}.json") or "{}")
    lines = undo.notice(previous, undo.read(database, backup))
    if confirm and lines and not confirm(lines):
        raise Refused("nothing is changed")
    # Between a crash and its next start systemd says activating, not active, and
    # the stop below cancels that start, so a refusal must bring it back.
    state = box.run(("systemctl", "show", "-p", "ActiveState", "--value", "hostboxd"))
    running = state.strip() in ("active", "activating", "reloading")
    stop_hostboxd(box)
    found = undo.read(database, backup)
    if confirm and (more := undo.since(lines, found, previous)) and not confirm(more):
        if running:  # as it was, which a half-done upgrade leaves stopped
            box.run(("systemctl", "start", "hostboxd"))
        kept = "runs again" if running else "stays stopped"
        raise Refused(f"nothing is changed, and hostboxd {kept} as it was")
    if saved_config(box).get("runtime") == "docker":
        unhold(box)  # a release that knows no holders cannot remove a held version
    if not moving:
        write(box, UPGRADING, json.dumps({"from": previous, "to": current}))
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
        start(box, changed)
    except Failed as why:
        raise Failed(f"{why}. {FINISH}") from why
    remove(box, UPGRADING)
    on_disk(box)
    for line in undo.left(found):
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
    for name, entry in release.templates.items():
        # A release may carry a template this host never loaded.
        if box.at(f"{TEMPLATES}/{name}/{entry['version']}").exists():
            keep_tags(box, name)
            latest = f"hostbox-template-{name}:latest"
            box.run(("docker", "tag", entry["version"], latest))


def tag_latest(box: Box, release: Release) -> None:
    """On Docker an old version lists only images tagged `latest` as templates, and
    removes one by its id, which the engine refuses while it has a second tag."""
    for name, entry in release.templates.items():
        if box.at(f"{TEMPLATES}/{name}/{entry['version']}").exists():
            repo = f"hostbox-template-{name}"
            box.run(("docker", "tag", entry["version"], f"{repo}:latest"))
            box.asks("docker", "rmi", f"{repo}:{entry['version']}")


def uninstall(
    box: Box,
    stop_machines: Callable[[], None],
    hostname: str,
    purge: bool = False,
    confirm: str | None = None,
) -> list[str]:
    if purge and confirm != hostname:
        raise Refused(f"--purge deletes every disk; it needs the name {hostname}")
    check_host(box)
    install_id = read(box, INSTALL_ID).strip()
    label = f"label={INSTALL_LABEL}={install_id}"
    if purge and not install_id:
        raise Refused("no install id here, so nothing says what is this install's")
    if not installed_here(box):
        raise Refused("hostbox is not installed here, so nothing is changed")
    config, service = saved_config(box), box.at(SERVICE).exists()
    stop_machines()
    docker = box.asks("docker", "version")
    if install_id and docker:
        stop_containers(box, label)
    if service:
        box.asks("systemctl", "stop", "hostboxd")
    check_stopped(box, "nothing is removed")
    if service:
        box.asks("systemctl", "disable", "hostboxd")
    if box.at(SLICE).exists():
        box.asks("systemctl", "stop", GUESTS)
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
    remove_temporaries(box)
    box.asks("systemctl", "daemon-reload")
    remove_homes(box)
    if box.at(OPT).exists():
        box.at(OPT).rmdir()
    if purge and not docker and config.get("runtime") == "docker":
        print("Docker does not answer, so no container, volume, or image is removed.")
    if purge:
        purge_data(box, label, docker)
        return []
    return [str(box.at(path)) for path in (DATA, CONFIG_DIR) if box.at(path).exists()]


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


def purge_data(box: Box, label: str, docker: bool) -> None:
    listing = (
        (("ps", "-aq"), ("rm", "-f")),
        (("volume", "ls", "-q"), ("volume", "rm")),
        (("network", "ls", "-q"), ("network", "rm")),
        (("image", "ls", "-q"), ("rmi",)),
    )
    for find, deleting in listing if docker else ():
        found = box.run(("docker", *find, "--filter", label)).split()
        if found:
            box.run(("docker", *deleting, *found))
    if docker:
        unhold(box)
    # A load recorded and killed before its marker is this install's too.
    loaded = set(box.at(TEMPLATES).glob("*/[!.]*")) if docker else set()
    for name, seen in found_before(box).items() if docker else ():
        loaded |= {
            box.at(f"{TEMPLATES}/{name}/{version}") for version in seen["images"]
        }
        for tag, image in seen["tags"].items():
            if box.asks("docker", "image", "inspect", image):
                box.asks("docker", "tag", image, f"hostbox-template-{name}:{tag}")
    for marker in sorted(loaded):
        remove_template(box, marker)
    remove_pool(box)
    for place in (DATA, CONFIG_DIR, RUN):
        remove_tree(box, place)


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
    changed = lay_down(box, rendered(fresh, wall, facts, allowed_hosts(config)))
    apply(box, changed, fresh)
    return True


def add_named_template(box: Box, template_id: str) -> None:
    check_host(box)
    version = installed_version(box)
    if version is None:
        raise Refused("hostbox is not installed here; run the installer first")
    home = box.at(OPT) / version
    add_template(box, home, Release.at(home / "release"), template_id)


def connect_lines(
    url: str | None, user: str, address: str, terminal: bool, pair: Callable[[], str]
) -> str:
    if url is None:
        return f"hostbox connect ssh://{user}@{address}\n{THEN}\n{EXPOSE_LATER}"
    if terminal:
        return f"hostbox connect {url} --pair {pair()}\n{THEN_HERE}"
    return f"hostbox connect {url}\n{PAIR_LATER}\n{THEN_HERE}"
