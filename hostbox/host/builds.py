"""What a `template build` makes on Docker, recorded before it is made, so the next
build and a purge remove what a killed run left, and nothing that is not its own."""

import fcntl
import json
import os
import re
import shutil
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from itertools import takewhile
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


def proxy_image(data: Path, tag: str, listed: list[str] | None,
                chain: Sequence[str] = ()) -> None:  # fmt: skip
    """The proxy image `hostboxd` builds: the images the engine held before this
    install's build of `tag`, kept until that build is recorded, then each image of the
    tag's `chain`, the image first, made since, parents first, and the tag, for the
    purge. A tag with no listing kept, one `hostboxd` found and did not build or has
    recorded already, records nothing."""
    with tagging(data):
        record = durable.read_json(data / "images.json") or {}
        first = record.setdefault("before", {})
        if listed is not None:
            first.setdefault(tag, listed)
        theirs = set(first.get(tag, chain))
        ours = list(takewhile(lambda image: image not in theirs, chain))
        found = record.setdefault("images", [])
        found += [image for image in reversed(ours) if image not in found]
        # The listing is of one build: once that build is recorded, or gave nothing,
        # it is dropped, so no image made later under the tag is taken for it.
        done = listed is None and first.pop(tag, None) is not None
        if listed is not None or done:
            durable.write(data / "images.json", json.dumps(record).encode())
    if ours:
        note(data, [tag], chain[0], lambda tag: "")


def unbuild(data: Path, docker: Callable[..., str]) -> None:
    """A tag still on what a build gave it goes back on what it named, or goes, and
    without the image's parents where they are recorded, which go by their ids."""
    named = set((durable.read_json(data / "images.json") or {}).get("images", ()))
    for tag, seen in (durable.read_json(data / "built.json") or {}).items():
        if now(docker, tag) != seen["gave"]:
            continue
        with suppress(Failed):  # the engine keeps a tag a container's image needs
            if seen["before"] and now(docker, seen["before"]):
                docker("tag", seen["before"], tag)
            else:
                docker("rmi", *["--no-prune"] * (seen["gave"] in named), tag)


def now(docker: Callable[..., str], ref: str) -> str:
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", ref).strip()
    except Failed:
        return ""


def before(data: Path, key: str, listed: list[str]) -> set[str]:
    """The images the engine held before this install's first build of `key`, which
    are not this install's, kept so a rerun knows what a killed build made."""
    with tagging(data):
        record = durable.read_json(data / "images.json") or {}
        if key not in (first := record.setdefault("before", {})):
            first[key] = listed
            durable.write(data / "images.json", json.dumps(record).encode())
        return set(first[key])


def made(data: Path, image: str) -> None:
    """An image this install's build made, by id, recorded as it is made."""
    with tagging(data):
        record = durable.read_json(data / "images.json") or {}
        if image not in (found := record.setdefault("images", [])):
            found.append(image)
            durable.write(data / "images.json", json.dumps(record).encode())


COUNT, JSON = "{{len .RepoTags}}", "{{json .RepoTags}}"


def unmade(data: Path, docker: Callable[..., str]) -> dict[str, str]:
    """What builds made goes by id, without force, each child before its parent and
    no parent with it, while no tag and no container holds it: what stays, and why."""
    record = durable.read_json(data / "images.json") or {}
    left = record.get("images", [])
    said: dict[str, str] = {}
    while True:
        kept = []
        for image in left:
            try:
                tags = docker("image", "inspect", "--format", COUNT, image)
                if tags.strip() != "0":
                    said[image] = "it carries a tag."
                else:
                    docker("rmi", "--no-prune", image)
                    continue
            except Failed as why:
                if "No such image" in str(why):
                    continue
                said[image] = str(why).split(" failed: ", 1)[-1]
            kept.append(image)
        if len(kept) == len(left):
            break
        left = kept
    if (data / "images.json").exists():
        record["images"] = left
        durable.write(data / "images.json", json.dumps(record).encode())
    return {image: said[image] for image in left}


def tags_of(docker: Callable[..., str], image: str) -> list[str]:
    try:
        return json.loads(docker("image", "inspect", "--format", JSON, image)) or []
    except (Failed, ValueError):
        return []


def ours(tags: list[str]) -> list[str]:
    """The tags hostbox gives, a template's and the proxy's; any other on an image is
    its owner's to remove."""
    return [t for t in tags if t.startswith(("hostbox-template-", "hostbox-egress:"))]


def plain(said: str) -> str:
    """The engine's words on one line, without control bytes, and no longer than 300."""
    said = " ".join("".join(c if c.isprintable() else " " for c in said).split())
    return said if len(said) <= 300 else said[:300] + "…"


def staying(docker: Callable[..., str], said: dict[str, str]) -> list[str]:
    """Each image `unmade` left that is still on the engine, with why, and the one
    command that removes them once what keeps them is gone: a tagged one by its tags,
    an untagged one by its id, each child before its parent, and no parent with it."""
    rows, rmi = [], []
    for image in reversed(said):  # recorded as made, so each parent before its child
        if not now(docker, image):
            continue
        tags = tags_of(docker, image)
        why = f"it carries the tag{'s' * (len(tags) > 1)} {' '.join(tags)}"
        if tags and not ours(tags):
            why += ", not hostbox's, so it is left out of the command"
        rows.append(f"  {image[7:19]} {' '.join(tags) or 'untagged'}: "
                    f"{why if tags else plain(said[image]).rstrip('.')}.")  # fmt: skip
        rmi += ours(tags) if tags else [image]
    if not rows:
        return []
    return [
        "Images this install's builds made stay on the engine:", *rows,
        f"Once nothing named above keeps them, these {len(rows)} images go: "
        f"docker rmi --no-prune {' '.join(rmi)}" if rmi else "None carries a tag "
        "of hostbox's, so hostbox names no command for them.",
    ]  # fmt: skip


def kept_since(
    data: Path, docker: Callable[..., str], by: str, older: str
) -> list[str]:
    """After a rollback: the step images nothing holds go, and what builds of `by`
    made and the engine keeps is named, since the older release may not read it."""
    unmade(data, docker)
    left = (durable.read_json(data / "images.json") or {}).get("images", [])
    tags: dict[str, list[str]] = {image: [] for image in left}
    for tag, seen in (durable.read_json(data / "built.json") or {}).items():
        if now(docker, tag) == seen["gave"]:
            tags.setdefault(seen["gave"], []).append(tag)
    said = []
    for image, names in tags.items():
        repo = names[0].partition(":")[0] if names else ""
        template = repo.removeprefix("hostbox-template-")
        what = f"template {template}" if template != repo else "image"
        said.append(
            f"Built by {by}, and kept: {what} {image[7:19]}. The machines of {older} "
            f"may use it, and a purge by {older} may leave it; once nothing uses it: "
            f"docker rmi {' '.join(names or [image])}"
        )
    return said


LISTED = ("image", "ls", "-a", "--no-trunc", "--filter", "label=hostbox.template",
          "--format", "{{.ID}} {{.Repository}}:{{.Tag}}")  # fmt: skip


BEFORE = "it was on the engine before this install"
SINCE = "made since this install began, and no record says it made it"
UNPLACED = "no record says whether it was on the engine before this install"
CREATED = "docker image inspect -f '{{.Created}}' <id>"


def labelled(
    docker: Callable[..., str], named: set[str], before: set[str] | None
) -> list[str]:
    """Each image with hostbox's label a purge leaves, but those `named` already, with
    why, and the one command that removes those made since the install that nothing
    else holds, newest first. With no record of what was `before`, none is offered."""
    tags: dict[str, list[str]] = {}
    try:
        for row in docker(*LISTED).splitlines():
            image, _, tag = row.partition(" ")
            if image and image not in named:
                tags.setdefault(image, []).extend([tag] * (tag != "<none>:<none>"))
    except Failed:
        ask = "docker image ls -a --filter label=hostbox.template"
        return [f"The engine did not answer, so which of hostbox's images stay: {ask}"]
    try:
        users = docker("ps", "-a", "--format", "{{.Names}} {{.Image}}").splitlines()
    except Failed:
        users = None
    rows, removable = [], []
    for image, names in tags.items():
        theirs = [tag for tag in names if not tag.startswith("hostbox-template-")]
        found = (row.partition(" ") for row in users or ())
        using = [name for name, _, ref in found if ref and used(image, names, ref)]
        if before is not None and image in before:
            why = BEFORE
        elif users is None and not theirs:
            why = "whether a container uses it is unknown, as the engine did not say"
        elif theirs or using:
            why = f"it carries the tag {theirs[0]}" if theirs else ""
            why = why or f"the container {using[0]} uses it"
        else:
            why = UNPLACED if before is None else SINCE
            removable += [] if before is None else names or [image]
        rows.append((image, names, why))
    loose = Counter(why for _, names, why in rows if not names)
    said: list[str] = []
    for image, names, why in rows:
        if names or loose[why] <= 10:
            said.append(f"  {image[7:19]} {' '.join(names) or 'untagged'}: {why}.")
        elif (count := f"  {loose[why]} untagged images: {why}.") not in said:
            said.append(count)
    head = ["These images with hostbox's label stay on the engine:"] * bool(said)
    if removable:
        rmi = f"docker rmi {' '.join(removable)}"
        said.append("hostbox cannot say who made those made since. If none is "
                    f"another checkout's or install's: {rmi}")  # fmt: skip
    if any(why == UNPLACED for _, _, why in rows):
        said.append(
            "This install began on a release that recorded none of the images on the "
            "engine before it, so none is offered for removal; to see when each was "
            f"made: {CREATED}"
        )
    return head + said


def used(image: str, tags: list[str], ref: str) -> bool:
    """A container names its image as it was made from it, or by a short id."""
    return (ref if ":" in ref else f"{ref}:latest") in tags or image[7:].startswith(
        ref.removeprefix("sha256:")
    )
