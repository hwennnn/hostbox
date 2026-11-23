"""What a `template build` makes on Docker, recorded before it is made, so the next
build and a purge remove what a killed run left, and nothing that is not its own."""

import fcntl
import json
import os
import re
import shutil
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from hostbox import durable
from hostbox.host.box import Failed

type Gone = Callable[..., bool]  # runs `docker ARGV`: is the object gone, or never was


@contextmanager
def recorded(data: Path, template_id: str, gone: Gone) -> Iterator[str]:
    """The run's record, locked for the run's life: the kernel drops the lock when
    the process ends, however it ends, so a record no one holds is a dead run's."""
    folder, run = data / "builds", uuid.uuid4().hex
    tags = [f"hostbox-candidate-{template_id}:{run}", f"hostbox-export-tools:{run}"]
    containers = [f"hostbox-{s}-{run}" for s in ("check", "source", "export")]
    record = {"tags": tags, "containers": containers, "folder": f".export-{run}"}
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    sweep(data, gone)
    made = os.open(folder / f"{run}.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(made, "w") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        file.write(json.dumps(record))
        file.flush()
        os.fsync(file.fileno())
        durable.sync(folder)
        try:
            yield run
        except BaseException:
            removed(data, folder / f"{run}.json", record, gone)
            raise
        # Each step removed what it made; the record stays if one could not.
        removed(data, folder / f"{run}.json", record, gone)


def sweep(data: Path, gone: Gone) -> list[str]:
    """Removes what each dead run's record names, and says which runs still live."""
    living = []
    for path in sorted(data.glob("builds/*")):
        with suppress(FileNotFoundError), path.open() as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                living.append(path.stem)
                continue
            if not (text := file.read()):  # unlocked for a moment as it is made
                continue
            with suppress(ValueError, AttributeError, TypeError):
                removed(data, path, json.loads(text), gone)
    return living


def living(data: Path) -> list[str]:
    """The runs whose records a process still holds, with nothing removed."""
    held = []
    for path in sorted(data.glob("builds/*")):
        with suppress(FileNotFoundError), path.open() as file:
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(path.stem)
    return held


def removed(data: Path, path: Path, record: dict, gone: Gone) -> None:
    """Only names that end in its run id; containers first, as their images stay."""
    run, containers, tags = path.stem, record.get("containers"), record.get("tags")
    ours = rf"hostbox-(check|source|export)-{run}|hostbox-export-tools:{run}"
    ours = re.compile(rf"{ours}|hostbox-candidate-[a-z0-9][a-z0-9_.-]*:{run}")
    names = [*containers, *tags]
    if not (re.fullmatch("[0-9a-f]{32}", run) and all(map(ours.fullmatch, names))):
        return
    done = [gone("rm", "-f", "--volumes", name) for name in containers]
    done += [gone("rmi", tag) for tag in tags]
    for folder in data.glob(f".export-{run}*"):
        shutil.rmtree(folder, ignore_errors=True)
    if all(done):
        path.unlink(missing_ok=True)


def note(data: Path, tags: list[str], image: str, now: Callable[[str], str],
         give: Callable[[], object] = lambda: None) -> None:  # fmt: skip
    """Each tag an install's build gives, and what it named before, for a purge,
    noted before `give` gives them, and with gc held off until it has."""
    with tagging(data):
        found = durable.read_json(data / "built.json") or {}
        for tag in tags:
            before = found[tag]["before"] if tag in found else now(tag)
            found[tag] = {"gave": image, "before": before}
        durable.write(data / "built.json", json.dumps(found).encode())
        give()


@contextmanager
def tagging(data: Path, wait: bool = True) -> Iterator[set[str]]:
    """What this install's builds tagged, all its gc removes, read while none tags."""
    with (data / ".built.lock").open("w") as lock:  # two builds may end at once
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        found = durable.read_json(data / "built.json") or {}
        yield {x["gave"] for x in found.values()}


def unbuild(data: Path, docker: Callable[..., str]) -> None:
    """A tag still on what a build gave it goes back on what it named, or goes."""
    for tag, seen in (durable.read_json(data / "built.json") or {}).items():
        if now(docker, tag) != seen["gave"]:
            continue
        with suppress(Failed):  # the engine keeps a tag a container's image needs
            if seen["before"] and now(docker, seen["before"]):
                docker("tag", seen["before"], tag)
            else:
                docker("rmi", tag)


def now(docker: Callable[..., str], ref: str) -> str:
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", ref).strip()
    except Failed:
        return ""
