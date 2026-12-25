"""Verify ownership of existing files and data before changing an install."""

import fcntl
import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, suppress
from fnmatch import fnmatchcase
from os.path import getsize, isfile, islink, lexists
from pathlib import Path, PurePosixPath
from tempfile import mkstemp

from hostbox.dirs import Dirs
from hostbox.host.box import Box, put, read, temporary
from hostbox.host.plan import Refused
from hostbox.host.units import FIREWALL_PATH, GUEST_SLICE, MARK, PINNED, PINS

OPT = "/opt/hostbox"
LINK = "/usr/local/bin/hostbox"
NEW_LINK = "/usr/local/bin/.hostbox.new"
DATA = "/var/lib/hostbox"
DATABASE = f"{DATA}/hostbox.sqlite3"
BACKUPS = f"{DATA}/backup"
SAVED = f"{BACKUPS}/.*.json"
TEMPLATES = f"{DATA}/templates"
FOUND = f"{DATA}/found.json"
LABELLED = f"{DATA}/labelled.json"
RUN = "/run/hostbox"
EXECS = f"{RUN}/execs"
UPGRADING = f"{DATA}/upgrading.json"
APPLYING = f"{DATA}/applying.json"
CONFIG_DIR = "/etc/hostbox"
CONFIG = f"{CONFIG_DIR}/config.toml"
INSTALL_ID = f"{CONFIG_DIR}/install_id"
ADOPTED = f"{CONFIG_DIR}/adopted"
PROVISIONAL = f"{CONFIG_DIR}/provisional"
TOKEN = f"{CONFIG_DIR}/token"
HOST_SIGNERS = f"{CONFIG_DIR}/allowed_signers"
MOUNTS = "/proc/self/mountinfo"
LOST = "lost+found"  # what a filesystem makes at its root, so not data
SERVICE = "/etc/systemd/system/hostboxd.service"
SLICE = f"/etc/systemd/system/{GUEST_SLICE}"
SYSCTL = "/etc/sysctl.d/90-hostbox.conf"
POOL_UNIT = "/etc/systemd/system/hostbox-pool.service"
POOL_IMAGE = "/var/lib/hostbox-pool.img"
SETTINGS = (SERVICE, SLICE, SYSCTL, CONFIG, FIREWALL_PATH)
WRITTEN = (
    *SETTINGS, TOKEN, INSTALL_ID, ADOPTED, PROVISIONAL, UPGRADING, APPLYING,
    f"{TEMPLATES}/*/*", POOL_UNIT, POOL_IMAGE, SAVED, FOUND, LABELLED,
)  # fmt: skip
MADE_MARK, DONE_MARK = "made-by-hostbox", "unpacked"
TOKEN_FORM = r"hbo_[A-Za-z0-9_-]{43}"
ID_FORM = r"[0-9a-f-]{36}\n"
MARKER_FORM = r"[0-9a-f]{64}\n"

type Proof = Callable[[Box, Path], bool]


def printed(path: Path | str) -> str:
    """A path as the owner's terminal shows it: a name may hold a newline or an
    escape sequence, which would forge a line or move the cursor."""
    name = str(path)
    return name if name.isprintable() else repr(name)[1:-1]


def foreign(*paths: Path) -> Refused:
    names, it = ", ".join(map(printed, paths)), "them" if len(paths) > 1 else "it"
    return Refused(f"hostbox did not make {names}: move {it} away, then run this again")


@contextmanager
def saying(left: str) -> Iterator[None]:
    """A refusal of the checks before a step says what the step has not touched."""
    try:
        yield
    except Refused as why:
        raise Refused(f"{why}; {left}") from None


def database_id(path: Path, sql: str = "SELECT install_id FROM meta") -> str | None:
    if any(map(islink, (path, f"{path}-wal", f"{path}-shm"))):
        return None
    try:
        with snapshot(path) as data:
            found = data.execute(sql).fetchone()
    except sqlite3.DatabaseError:
        return None
    return found[0] if found else None


@contextmanager
def snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """One read transaction under SQLite's own locks, so a writer that starts, commits,
    or closes during it changes nothing it sees, and no file changes."""
    try:
        data = reader(path)
    except sqlite3.OperationalError:  # the last writer folded the WAL in, or one came
        data = reader(path)
    with closing(data):
        yield data


def reader(path: Path) -> sqlite3.Connection:
    """Joins a live WAL without writing its index. Otherwise no writer holds the store,
    or one crashed: this locks writers out, reads the WAL into heap memory, never opens
    `-shm`, and folds nothing in; with no WAL, the close removes the one it made."""
    wal, shm = f"{path}-wal", f"{path}-shm"
    if islink(wal) or (lexists(wal) and not isfile(wal)):
        why = f"{wal} is not a file, so the commits it may hold cannot be read"
        raise sqlite3.OperationalError(why)
    live = all(isfile(part) and not islink(part) for part in (wal, shm))
    mode, first = "ro&readonly_shm=1", ()
    if not live:
        mode, first = "rw", ("PRAGMA query_only=ON", "PRAGMA locking_mode=EXCLUSIVE")
    had = lexists(wal), lexists(shm)
    data = sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, autocommit=True)
    try:
        for sql in (*first, "BEGIN", "SELECT count(*) FROM sqlite_master"):
            data.execute(sql).fetchone()
        if not live:  # decided under the lock, so a writer that came and went counts
            came = (lexists(shm) and not had[1]) or (isfile(wal) and getsize(wal) > 0)
            data.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, had[0] or came)
    except sqlite3.Error:
        data.close()
        raise
    return data


def installed_version(box: Box) -> str | None:
    link = box.at(LINK)
    home = link.readlink().parent.parent if link.is_symlink() else None
    return home.name if home and home.parent == box.at(OPT) else None


def is_home(path: Path) -> bool:
    marks = (path / MADE_MARK, path / DONE_MARK)
    return not path.is_symlink() and any(mark.exists() for mark in marks)


def staged(box: Box, version: str) -> tuple[Path, Path]:
    """Where a version folder is made until its mark is in it, by a name only this
    install's id gives, and the name it then takes, so it never stands unmarked."""
    opt, recorded = box.at(OPT), read(box, INSTALL_ID).strip()
    if lexists(opt):
        return opt / f".{version}.{recorded}", opt / version
    return opt.parent / f".hostbox.{recorded}", opt


def unmarked(box: Box) -> list[Path]:
    path, opt = box.at(INSTALL_ID), box.at(OPT)
    if not shaped(ID_FORM)(box, path):
        return []
    recorded = path.read_text().strip()
    named = re.compile(rf"\.[0-9][0-9A-Za-z.+-]*\.{re.escape(recorded)}")
    inside = opt.iterdir() if folder(box, opt) else ()
    found = [path for path in inside if named.fullmatch(path.name)]
    found.append(opt.parent / f".hostbox.{recorded}")
    return [path for path in found if folder(box, path)]


def homes(box: Box) -> list[Path]:
    opt = box.at(OPT)
    ours = opt.is_dir() and not opt.is_symlink()
    return list(filter(is_home, opt.iterdir())) if ours else []


def foreign_in_opt(box: Box) -> list[Path]:
    opt = box.at(OPT)
    if not lexists(opt):
        return []
    if opt.is_symlink() or not opt.is_dir():
        return [opt]
    found = list(opt.iterdir())
    ours = set(unmarked(box))
    return [p for p in found if not (is_home(p) or p in ours)] if found else [opt]


def check_home(home: Path) -> None:
    inside = home.resolve()
    links = (path for path in home.rglob("*") if path.is_symlink())
    if out := [path for path in links if not path.resolve().is_relative_to(inside)]:
        raise foreign(*out)


def check_opt(box: Box) -> None:
    if taken := foreign_in_opt(box):
        raise foreign(*taken)
    for home in homes(box):
        check_home(home)


def plain(_: Box, path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def folder(_: Box, path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def shaped(form: str) -> Proof:
    def proof(box: Box, path: Path) -> bool:
        text = path.read_text(errors="replace") if plain(box, path) else ""
        return re.fullmatch(form, text) is not None

    return proof


def marked(box: Box, path: Path) -> bool:
    return plain(box, path) and path.read_bytes().startswith(MARK.encode())


def marked_or_torn(box: Box, path: Path) -> bool:
    """The config alone: one a power loss left empty or all zero bytes holds
    nothing to keep, so a rerun writes it again. No other file's emptiness
    proves anything, least of all the unit the pool image is owned through."""
    torn = plain(box, path) and not path.read_bytes().strip(b"\0")
    return marked(box, path) or torn


def pool_image(box: Box, path: Path) -> bool:
    return plain(box, path) and marked(box, box.at(POOL_UNIT))


def our_link(box: Box, _: Path) -> bool:
    return installed_version(box) is not None


def into_opt(box: Box, path: Path) -> bool:
    return path.is_symlink() and path.readlink().parent.parent.parent == box.at(OPT)


def record(box: Box, path: Path) -> bool:
    try:
        return plain(box, path) and set(json.loads(path.read_text())) == {"from", "to"}
    except (ValueError, TypeError):
        return False


def unapplied(box: Box, path: Path) -> bool:
    try:
        found = json.loads(path.read_text()) if plain(box, path) else None
    except ValueError:
        return False
    names = (*SETTINGS, POOL_UNIT)
    return isinstance(found, list) and all(name in names for name in found)


def saved(box: Box, path: Path) -> bool:
    try:
        found = json.loads(path.read_text()) if plain(box, path) else None
    except ValueError:
        return False
    if not isinstance(found, dict):
        return False
    names = found.keys()
    marked = all(str(text).startswith(MARK) for text in found.values())
    return set(SETTINGS) <= names <= {*SETTINGS, POOL_UNIT} and marked


def found_record(box: Box, path: Path) -> bool:
    try:
        seen = json.loads(path.read_text()).values() if plain(box, path) else None
        return seen is not None and all(
            isinstance(each["tags"], dict) and isinstance(each["images"], dict)
            for each in seen
        )
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def labelled_record(box: Box, path: Path) -> bool:
    try:
        seen = json.loads(path.read_text()) if plain(box, path) else None
        images = seen["images"] if isinstance(seen, dict) else None
        return isinstance(images, list) and all(isinstance(x, str) for x in images)
    except (ValueError, TypeError, KeyError):
        return False


def control_socket(_: Box, path: Path) -> bool:
    return stat.S_ISSOCK(path.lstat().st_mode)


def claim_strays(_: Box, path: Path) -> list[Path]:
    return sorted(entry for entry in path.iterdir() if not entry.is_symlink())


def uid_claims(box: Box, path: Path) -> bool:
    return folder(box, path) and not claim_strays(box, path)


def execs_strays(box: Box, path: Path) -> list[Path]:
    def kept(entry: Path) -> bool:
        token = entry.name.replace("_", "")
        named = token.isascii() and token.isalnum() and plain(box, entry)
        one = named and entry.stat().st_nlink == 1 and entry.stat().st_size <= 64
        return one and re.fullmatch("([0-9a-f]{64})?", entry.read_text()) is not None

    if path.stat().st_mode & 0o022:
        return [path]
    return sorted(entry for entry in path.iterdir() if not kept(entry))


def kept_execs(box: Box, path: Path) -> bool:
    """The Docker runtime's engine id of each exec, a plain file named by its token."""
    return folder(box, path) and not execs_strays(box, path)


def proves_execs(home: Path) -> bool:
    """Whether a release's own code proves the kept ids, and so uses them."""
    code = home.glob("lib/python*/site-packages/hostbox/host/own.py")
    return any("def kept_execs" in path.read_text() for path in code)


def checked_record(path: Path) -> os.stat_result:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o022 or info.st_nlink != 1 or info.st_size > 256):
        raise foreign(path)
    return info


def guard_restart(box: Box, stopped: ExitStack) -> int:
    """Exclude PID claims even on a retry after identity retirement."""
    run = box.at(RUN)
    pid = run / "hostboxd.pid"
    try:
        run.mkdir(mode=0o755, parents=True, exist_ok=True)
        info = run.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022):
            raise foreign(run)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            before = checked_record(pid)
        except FileNotFoundError:
            # A legacy install may never have started. Leave the empty inode
            # for the daemon to claim, never invent a PID for an existing pair.
            if lexists(run / "hostboxd.identity"):
                raise foreign(pid) from None
            flags |= os.O_CREAT | os.O_EXCL
            before = None
        fd = os.open(pid, flags, 0o600)
        stopped.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        lock = os.fstat(fd)
        if ((before and not os.path.samestat(before, lock))
                or not os.path.samestat(lock, checked_record(pid))):
            raise foreign(pid)
        return fd
    except OSError as error:
        raise Refused("cannot verify the stopped daemon's PID lock") from error


def retire_identity(box: Box, fd: int) -> None:
    """Retire only a proven publication while guard_restart excludes startup."""
    where = Dirs(box.at(CONFIG_DIR), box.at(DATA), box.at(RUN))
    identity = where.run / "hostboxd.identity"
    pid, url = where.run / "hostboxd.pid", where.run / "hostboxd.url"
    try:
        initial = checked_record(identity)
    except FileNotFoundError:
        return
    try:
        info = where.config.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022):
            raise foreign(identity)
        published = checked_record(url)
        lock = os.fstat(fd)
        number, address = os.read(fd, 257), url.read_text()
        endpoint = re.fullmatch(r"http://127[.]0[.]0[.]1:([0-9]{1,5})", address)
        if (not number.isdigit() or not 0 < int(number) < 2**31
                or not endpoint or not 0 < int(endpoint[1]) <= 65535):
            raise foreign(identity)

        # systemd preserves the pair if the next start claims the PID but fails
        # before publish(). Only a complete older pair can name a previous PID.
        record = identity.read_text()
        written = published.st_mtime_ns
        if initial.st_mtime_ns > written:
            raise foreign(identity)
        published_pid = int(number)
        if written < lock.st_mtime_ns:
            fields = record.split()
            if len(fields) != 4:
                raise foreign(identity)
            published_pid = int(fields[2])
        elif initial.st_mtime_ns < lock.st_mtime_ns:
            raise foreign(identity)
        if (not 0 < published_pid < 2**31
                or record != where.binding(published_pid, address)
                or not os.path.samestat(lock, checked_record(pid))
                or not os.path.samestat(published, checked_record(url))
                or not os.path.samestat(initial, checked_record(identity))):
            raise foreign(identity)
        identity.unlink()
    except (OSError, ValueError) as error:
        raise Refused("cannot verify the stopped daemon's identity") from error


RUN_FILES: tuple[tuple[str, Proof], ...] = (
    ("hostboxd.identity", plain),
    ("hostboxd.pid", plain), ("hostboxd.log", plain), ("hostboxd.url", plain),
    ("egress-*.sock", control_socket), ("uids", uid_claims), ("execs", kept_execs),
)  # fmt: skip


def run_strays(box: Box, path: Path) -> list[Path]:
    found = []
    for entry in sorted(path.iterdir()):
        rows = [proof for row, proof in RUN_FILES if fnmatchcase(entry.name, row)]
        if not any(proof(box, entry) for proof in rows):
            found += strays(box, entry, rows[-1]) if rows else [entry]
    return found


def run_folder(box: Box, path: Path) -> bool:
    return folder(box, path) and not run_strays(box, path)


def database(box: Box, path: Path) -> bool:
    return plain(box, path) and database_id(path) is not None


def backup(box: Box, path: Path) -> bool:
    ids = database_id(box.at(DATABASE)), read(box, INSTALL_ID).strip()
    return plain(box, path) and database_id(path) in ids


def mounts(box: Box) -> set[str]:
    """Each mount at DATA or beneath it, as its path under DATA: "" is DATA itself."""
    found = set()
    for row in (line.split() for line in read(box, MOUNTS).splitlines()):
        at = row[4] if len(row) > 4 else ""
        at = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), at)  # as \\040
        if at == DATA or at.startswith(f"{DATA}/"):
            found.add(at[len(DATA) + 1 :])
    return found


def mounted(box: Box) -> bool:
    """Whether a filesystem, hostbox's pool or the owner's, is mounted at DATA."""
    return "" in mounts(box)


def at_data(box: Box) -> list[str]:
    """The source of each mount at DATA, in the order made: the last is on top."""
    rows = (line.partition(" - ") for line in read(box, MOUNTS).splitlines())
    return [
        (below.split()[1:2] or [""])[0]
        for fields, _, below in rows
        if fields.split()[4:5] == [DATA]
    ]


def check_stack(box: Box) -> None:
    """A path names only the mount on top, so nothing is proved or unmounted by it
    while one filesystem is mounted over another at DATA."""
    if len(found := at_data(box)) > 1:
        raise Refused(
            f"two filesystems are mounted at {DATA}, one over the other "
            f"({', '.join(found)}): unmount the upper one, sudo umount {DATA}, "
            "then run this again; nothing is changed"
        )


def pool_mounted(box: Box) -> bool:
    """Whether what is mounted at DATA is hostbox's pool: a loop on its image."""
    loop = (at_data(box)[-1:] or [""])[0].removeprefix("/dev/")
    if not re.fullmatch(r"loop[0-9]+", loop):
        return False
    backing = read(box, f"/sys/block/{loop}/loop/backing_file").strip()
    return backing.removesuffix(" (deleted)") == POOL_IMAGE


def check_schema(box: Box, known: int) -> None:
    """A release removes only what it can read the records of."""
    path, sql = box.at(DATABASE), "SELECT schema_version FROM meta"
    found = database_id(path, sql) if plain(box, path) else None
    if found is not None and int(found) > known:
        raise Refused(
            f"a newer release of hostbox wrote {DATABASE}, and this one cannot read "
            "all its records of what to remove: run the purge with the release "
            "last installed; nothing is removed"
        )


def data_strays(box: Box, path: Path) -> list[Path]:
    made = {path / LOST} if mounted(box) else set()
    return [] if lexists(box.at(DATABASE)) else sorted(set(path.iterdir()) - made)


def data_folder(box: Box, path: Path) -> bool:
    return folder(box, path) and not data_strays(box, path)


def check_owner(box: Box) -> None:
    """hostboxd runs as root and starts only on a data folder root owns."""
    path = box.at(DATA)
    if folder(box, path) and (uid := path.stat().st_uid) != os.geteuid():
        raise Refused(
            f"{DATA} belongs to uid {uid}, and hostboxd runs as root and starts only "
            f"on a folder root owns: sudo chown root: {DATA}, then run this again; "
            "nothing is changed"
        )


def config_strays(box: Box, path: Path) -> list[Path]:
    names = (CONFIG, FIREWALL_PATH, TOKEN, INSTALL_ID, ADOPTED, PROVISIONAL)
    known = {box.at(place) for place in names}
    known |= set(map(temporary, known)) | {box.at(HOST_SIGNERS)}
    return sorted(set(path.iterdir()) - known)


def config_folder(box: Box, path: Path) -> bool:
    return folder(box, path) and not config_strays(box, path)


STRAYS: dict[Proof, Callable[[Box, Path], list[Path]]] = {
    config_folder: config_strays, data_folder: data_strays, run_folder: run_strays,
    uid_claims: claim_strays, kept_execs: execs_strays,
}  # fmt: skip


def strays(box: Box, path: Path, proof: Proof) -> list[Path]:
    """What a folder holds that its proof does not take, so a refusal names that
    and not the folder; the folder itself where it is not one or no entry is."""
    find = STRAYS.get(proof)
    return (find(box, path) if find and folder(box, path) else []) or [path]


PROOFS: tuple[tuple[str, Proof], ...] = (
    (LINK, our_link),
    (NEW_LINK, into_opt),
    (SERVICE, marked),
    (SLICE, marked),
    *((pins, folder) for pins in PINS),
    *((f"{pins}/50-{name}.conf", plain) for pins in PINS for name in PINNED),
    (SYSCTL, marked),
    (POOL_UNIT, marked),
    (POOL_IMAGE, pool_image),
    (CONFIG_DIR, config_folder),
    (CONFIG, marked_or_torn),
    (FIREWALL_PATH, marked),
    (TOKEN, shaped(TOKEN_FORM)),
    (INSTALL_ID, shaped(ID_FORM)),
    (ADOPTED, shaped(r"[0-9]+\n")),
    (PROVISIONAL, shaped(ID_FORM)),
    (DATA, data_folder),
    (UPGRADING, record),
    (APPLYING, unapplied),
    (DATABASE, database),
    (f"{DATABASE}-*", plain),
    (BACKUPS, folder),
    (f"{BACKUPS}/[!.]*", backup),
    (SAVED, saved),
    (TEMPLATES, folder),
    (f"{TEMPLATES}/*", folder),
    (f"{TEMPLATES}/vmlinux-*", plain),
    (f"{TEMPLATES}/*-*.ext4", plain),
    (f"{TEMPLATES}/*-*.hosts", plain),
    (f"{TEMPLATES}/.*.new", plain),
    (f"{TEMPLATES}/*/*", shaped(MARKER_FORM)),
    (FOUND, found_record),
    (LABELLED, labelled_record),
    (RUN, run_folder),
    (EXECS, kept_execs),
    *((str(temporary(PurePosixPath(path))), plain) for path in WRITTEN),
)


def claim(box: Box, path: str) -> None:
    place = PurePosixPath(path)
    for step in (*reversed(place.parents), place):
        proofs = [proof for row, proof in PROOFS if fnmatchcase(str(step), row)]
        if step == place and not proofs:
            raise KeyError(path)
        if proofs and lexists(box.at(str(step))):
            if not proofs[-1](box, at := box.at(str(step))):
                raise foreign(*strays(box, at, proofs[-1]))


def check_data(box: Box, adopt: bool) -> None:
    path = box.at(DATABASE)
    recorded, found = read(box, INSTALL_ID).strip(), None
    if lexists(path):
        found = database_id(path)
    if found is None or adopt or found == recorded or provisional(box):
        return
    if recorded or installed_version(box) is None:
        raise Refused(f"{path.parent} holds install {found}; --adopt takes it over")


def check_places(box: Box, adopt: bool = False) -> None:
    for place, _ in PROOFS:
        wild = "*" in place
        found = box.root.glob(place.lstrip("/")) if wild else [box.at(place)]
        for path in found:
            claim(box, f"/{path.relative_to(box.root)}")
    check_data(box, adopt)


def check_host(box: Box, adopt: bool = False) -> None:
    check_opt(box)
    check_places(box, adopt)


def provisional(box: Box) -> bool:
    """An id a first install wrote before it saw the pool: the id of a database the
    pool's mount shows takes its place."""
    recorded = read(box, INSTALL_ID).strip()
    return bool(recorded) and read(box, PROVISIONAL).strip() == recorded


def installed_here(box: Box) -> bool:
    data = read(box, INSTALL_ID) and lexists(box.at(DATABASE))
    return bool(installed_version(box) or homes(box) or data)


def write(
    box: Box, path: str, text: str, mode: int = 0o644, group: str | None = None
) -> bool:
    claim(box, path)
    return put(box, path, text, mode, group)


def remove(box: Box, path: str) -> None:
    claim(box, path)
    box.at(path).unlink(missing_ok=True)


def pinned(box: Box) -> list[str]:
    """The slice's limits `set-property` keeps; any other drop-in is the owner's."""
    found = (f"{pins}/50-{name}.conf" for pins in PINS for name in PINNED)
    return [path for path in found if lexists(box.at(path))]


def unpin(box: Box) -> bool:
    found = pinned(box)
    for path in found:
        remove(box, path)
    for pins in PINS:
        if folder(box, box.at(pins)) and not any(box.at(pins).iterdir()):
            claim(box, pins)
            box.at(pins).rmdir()
    return bool(found)


def remove_temporaries(box: Box) -> None:
    for row in WRITTEN:
        for path in box.root.glob(str(temporary(PurePosixPath(row))).lstrip("/")):
            claim(box, f"/{path.relative_to(box.root)}")
            path.unlink()


LEFTOVERS = (
    (DATA, re.compile(r"\.hostbox\.sqlite3\.[a-z0-9_]{8}\.tmp")),
    (BACKUPS, re.compile(r"\.[0-9]+(\.[0-9]+)*\.sqlite3\.[a-z0-9_]{8}(\.tmp)?")),
)


def remove_leftovers(box: Box) -> None:
    """The copy a rollback and the backup an upgrade make under a temporary name,
    which a cut leaves: each name is one mkstemp gives, beside its database."""
    for place, name in LEFTOVERS:
        found = box.at(place).iterdir() if folder(box, box.at(place)) else ()
        for path in found:
            if name.fullmatch(path.name) and plain(box, path):
                path.unlink()


def remove_tree(box: Box, path: str) -> None:
    claim(box, path)
    if path == DATA and (under := mounts(box)):
        if pool_mounted(box):
            raise Refused(f"hostbox's pool is still mounted at {DATA}, so it stays")
        return empty_mount(box, under)
    if box.at(path).exists():
        shutil.rmtree(box.at(path))


def empty_mount(box: Box, under: set[str]) -> None:
    """A mount at the data folder or beneath it stays, the owner's own, and so does
    what a filesystem made at its root and all a mount beneath holds. A file that
    cannot go is named, so the rest of the purge still runs."""
    data, left = box.at(DATA), []

    def clear(path: Path, at: str) -> None:
        for child in path.iterdir():
            name = f"{at}/{child.name}".lstrip("/")
            try:
                if name in under:
                    print(f"{DATA}/{name} is a mount, so it stays as it is.")
                elif (name, "" in under) == (LOST, True):
                    continue
                elif folder(box, child):
                    clear(child, name)
                    child.rmdir()
                else:
                    child.unlink()
            except OSError as why:
                left.append(f"{child}: {why.strerror}")

    clear(data, "")
    if "" in under:
        said = "unmount it once nothing needs it"
        print(f"{DATA} is a mount, so it stays, emptied: {said}.")
    else:
        with suppress(OSError):
            data.rmdir()
    for line in left:
        print(f"Could not remove {line}")


def remove_homes(box: Box, *keep: str) -> None:
    for home in (*homes(box), *unmarked(box)):
        if home.name not in keep:
            check_home(home)
            shutil.rmtree(home)


def spare(beside: Path) -> Path:
    made, name = mkstemp(prefix=f".{beside.name}.", dir=beside.parent)
    os.close(made)
    return Path(name)
