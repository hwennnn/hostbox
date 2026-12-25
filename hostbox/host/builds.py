"""What a `template build` makes on Docker, recorded before it is made, so the next
build and a purge remove what a killed run left, and nothing that is not its own."""

import fcntl
import json
import logging
import os
import re
import shutil
import sys
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from itertools import takewhile
from pathlib import Path

from hostbox import durable
from hostbox.egress import docker as egress
from hostbox.host.box import Failed

type Gone = Callable[..., bool]  # runs `docker ARGV`: is the object gone, or never was


def read(path: Path) -> object:
    """What a record holds, read here, as read_json removes one cut short."""
    return json.loads(path.read_bytes()) if path.exists() else {}


def strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def held(path: Path) -> dict | str:
    """`built.json` or `images.json` as its readers index it, or why it cannot be
    told what the record holds; it is never removed or written over then."""
    try:
        found = read(path)
    except (OSError, ValueError, RecursionError) as error:
        return f"it could not read {path}: {getattr(error, 'strerror', 0) or error}"
    if path.name == "built.json":
        whole = isinstance(found, dict) and all(
            isinstance(seen, dict) and strings([seen.get("gave"), seen.get("before")])
            for seen in found.values()
        )
    else:
        first = found.get("before", {}) if isinstance(found, dict) else None
        lists = [found.get(key, []) for key in ("images", "made", "pulled")] if (
            isinstance(first, dict)) else [None]  # fmt: skip
        kept = first.values() if isinstance(first, dict) else [None]
        whole = all(map(strings, [*lists, *kept]))
    return found if whole else f"{path} holds a value of another shape"


SAID: set[str] = set()


def unrecorded(why: str) -> None:
    """One line a process for a record a build adds nothing to, as it goes on."""
    if why not in SAID:
        SAID.add(why)
        logging.getLogger(__name__).warning(  # as is, where no logging is set up
            "hostbox records nothing of this build, as %s, and leaves that file as it "
            "is; the build goes on, and a purge may leave what it made, and says so",
            why,
        )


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
        if isinstance(found := held(data / "built.json"), str):
            unrecorded(found)
            give()
            return
        for tag in tags:
            before = found[tag]["before"] if tag in found else now(tag)
            found[tag] = {"gave": image, "before": before}
        durable.write(data / "built.json", json.dumps(found).encode())
        give()


@contextmanager
def tagging(
    data: Path, wait: bool = True, unread: Callable[[str], Exception] | None = None
) -> Iterator[set[str]]:
    """What this install's builds tagged, all its gc removes, read while none tags;
    `unread` is raised, with why, when that cannot be told."""
    with (data / ".built.lock").open("w") as lock:  # two builds may end at once
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        if isinstance(found := held(data / "built.json"), str) and unread:
            raise unread(f"hostbox cannot tell which images this install's builds "
                         f"tagged, as {found}, so it removes none")  # fmt: skip
        yield set() if isinstance(found, str) else {x["gave"] for x in found.values()}


def proxy_image(data: Path, tag: str, listed: list[str] | None,
                chain: Sequence[str] = (), rooted: bool = False) -> None:  # fmt: skip
    """The proxy image `hostboxd` builds: the images the engine held before this
    install's build of `tag`, kept until that build is recorded, then each image of the
    tag's `chain`, the image first, made since, parents first, and the tag, for the
    purge. A chain `rooted` at the one image with no parent, every image of it new,
    ends at the base the build pulled, so that is recorded as pulled and the rest as
    made. A tag with no listing kept, one `hostboxd` found and did not build or has
    recorded already, records nothing."""
    with tagging(data):
        if isinstance(record := held(data / "images.json"), str):
            return unrecorded(record)
        first = record.setdefault("before", {})
        if listed is not None:
            first.setdefault(tag, listed)
        theirs = set(first.get(tag, chain))
        ours = list(takewhile(lambda image: image not in theirs, chain))
        found = record.setdefault("images", [])
        found += credit(record, [x for x in reversed(ours) if x not in found])
        whole = len(chain) > 1 and len(ours) == len(chain)
        root = whole and chain[-1]  # pulled if rooted; if the walk was cut, unknown
        for image in reversed(ours):  # the built image is never the root
            if image == root and not rooted:
                continue
            known = record.setdefault("pulled" if image == root else "made", [])
            known += [image] * (image not in known)
        # The listing is of one build: once that build is recorded, or gave nothing,
        # it is dropped, so no image made later under the tag is taken for it.
        done = listed is None and first.pop(tag, None) is not None
        if listed is not None or done:
            durable.write(data / "images.json", json.dumps(record).encode())
    if ours:
        note(data, [tag], chain[0], lambda tag: "")


def unbuild(data: Path, docker: Callable[..., str]) -> list[str]:
    """A tag still on what a build gave it goes back on what it named, or goes, and
    without the image's parents where they are recorded, which go by their ids, or
    where it cannot be told what is recorded: what it could not tell."""
    if isinstance(built := held(data / "built.json"), str):
        said = "so it moves none, and they and their images stay."
        return [f"hostbox cannot tell which tags this install's builds gave, as "
                f"{built}, {said}"]  # fmt: skip
    record = held(data / "images.json")
    named = {*record.get("images", ())} if isinstance(record, dict) else None
    for tag, seen in built.items():
        if now(docker, tag) != seen["gave"]:
            continue
        with suppress(Failed):  # the engine keeps a tag a container's image needs
            if seen["before"] and now(docker, seen["before"]):
                docker("tag", seen["before"], tag)
            else:
                keep = named is None or seen["gave"] in named
                docker("rmi", *["--no-prune"] * keep, tag)
    return []


def now(docker: Callable[..., str], ref: str) -> str:
    try:
        return docker("image", "inspect", "--format", "{{.Id}}", ref).strip()
    except Failed:
        return ""


def before(data: Path, key: str, listed: list[str]) -> set[str]:
    """The images the engine held before this install's first build of `key`, which
    are not this install's, kept so a rerun knows what a killed build made."""
    with tagging(data):
        if isinstance(record := held(data / "images.json"), str):
            unrecorded(record)
            return set(listed)
        if key not in (first := record.setdefault("before", {})):
            first[key] = listed
            durable.write(data / "images.json", json.dumps(record).encode())
        return set(first[key])


def made(data: Path, image: str) -> None:
    """An image this install's build made, by id, recorded as it is made."""
    with tagging(data):
        if isinstance(record := held(data / "images.json"), str):
            return unrecorded(record)
        lists = [record.setdefault(key, []) for key in ("images", "made")]
        if image not in lists[0]:
            credit(record, [image])
        if [found.append(image) for found in lists if image not in found]:
            durable.write(data / "images.json", json.dumps(record).encode())


def pulled(data: Path, image: str) -> None:
    """The base an image of hostbox's own was built on, which its build pulled, by id,
    first, so that a purge, which removes each child before its parent, removes it
    last."""
    with tagging(data):
        if isinstance(record := held(data / "images.json"), str):
            return unrecorded(record)
        lists = [record.setdefault(key, []) for key in ("images", "pulled")]
        if image not in lists[0]:
            lists[0].insert(0, credit(record, [image])[0])
        lists[1] += [image] * (image not in lists[1])
        durable.write(data / "images.json", json.dumps(record).encode())


COUNT, JSON = "{{len .RepoTags}}", "{{json .RepoTags}}"
INSPECT = ("image", "inspect", "--format", "{{.Id}}")
PARENT = '{{index . "Parent"}}'  # where `.Parent` fails on an image with none
PULLED = "pulled by this install's build"
UNREAD = "could not read its tags, so it stays"


def users(docker: Callable[..., str], image: str) -> str:
    """Which container is made from the image or one built on it, or that none
    can be told."""
    try:
        found = docker("ps", "-a", "--filter", f"ancestor={image}", "--format",
                       "{{.Names}}").split()  # fmt: skip
    except Failed as why:
        said = plain(str(why).split(" failed: ", 1)[-1])
        return f"hostbox could not tell whether a container uses it: {said}"
    return f"the container {found[0]} uses it" if found else ""


def by_pull(tags: list[str]) -> bool:
    """Only the reference a pull by digest gives, which `docker tag` refuses to give,
    so no one tagged the image: whether a pulled base may go, never whether it was."""
    return all("@sha256:" in tag for tag in tags)


def why_kept(docker: Callable[..., str], image: str, pulled: bool = False) -> str:
    """Why a recorded image stays, or "" once it is gone. A lookup that fails is
    unknown, so what it would have allowed is not done."""
    try:
        if docker("image", "inspect", "--format", COUNT, image).strip() != "0":
            if not pulled:
                return "it carries a tag."
            if (tags := tags_of(docker, image)) is None:
                return f"{PULLED}, and hostbox {UNREAD}."
            if not by_pull(tags):
                return "it carries a tag."
        if pulled and (using := users(docker, image)):
            return f"{PULLED}, and {using}."
        docker("rmi", "--no-prune", image)
        return ""
    except Failed as why:
        if "No such image" in str(why):
            return ""
        said = str(why).split(" failed: ", 1)[-1]
        return f"{PULLED}, and the engine keeps it: {said}" if pulled else said


def unmade(data: Path, docker: Callable[..., str]) -> dict[str, str]:
    """What builds made goes by id, without force, each child before its parent and
    no parent with it, while no tag and no container holds it, and so does a base
    they pulled that only its pull's reference names: what stays, and why."""
    if isinstance(record := held(data / "images.json"), str):
        return {}  # `staying` says why
    left, pulled = record.get("images", []), set(record.get("pulled", ()))
    said: dict[str, str] = {}
    while True:
        kept = []
        for image in left:
            if why := why_kept(docker, image, image in pulled):
                said[image] = why
                kept.append(image)
        if len(kept) == len(left):
            break
        left = kept
    if (data / "images.json").exists():
        for key in {"images", "pulled", "made"} & record.keys():
            record[key] = [image for image in record[key] if image in left]
        durable.write(data / "images.json", json.dumps(record).encode())
    return {image: said[image] for image in left}


def tags_of(docker: Callable[..., str], image: str) -> list[str] | None:
    """The image's references, or None when the engine's answer is not known."""
    try:
        tags = json.loads(docker("image", "inspect", "--format", JSON, image)) or []
    except (Failed, ValueError):
        return None
    known = isinstance(tags, list) and all(isinstance(tag, str) for tag in tags)
    return tags if known else None


def ours(tags: list[str]) -> list[str]:
    """The tags hostbox gives, a template's and the proxy's; any other on an image is
    its owner's to remove."""
    return [t for t in tags if t.startswith(("hostbox-template-", "hostbox-egress:"))]


def plain(said: str) -> str:
    """The engine's words on one line, without control bytes, and no longer than 300."""
    said = " ".join("".join(c if c.isprintable() else " " for c in said).split())
    return said if len(said) <= 300 else said[:300] + "…"


def staying(docker: Callable[..., str], said: dict[str, str], data: Path) -> list[str]:
    """Each image `unmade` left that is still on the engine, with why, and the one
    command that removes them once what keeps them is gone: a tagged one by its tags,
    an untagged one by its id, each child before its parent, and no parent with it.
    Which was pulled is the record's, not the tags'."""
    if isinstance(record := held(data / "images.json"), str):
        return [f"hostbox cannot tell which images this install's builds made, as "
                f"{record}, so it removes none, and those images stay."]  # fmt: skip
    rows, rmi, how, pulled = [], [], "made", set(record.get("pulled", ()))
    for image in reversed(said):  # recorded as made, so each parent before its child
        if not now(docker, image):
            continue
        if image not in record.get("made", ()):  # only what the record says is claimed
            how = "made or pulled"
        if (tags := tags_of(docker, image)) is None:  # so the command cannot name it
            rows.append(f"  {image[7:19]} (tags unread): {plain(said[image])}")
            continue
        why = f"it carries the tag{'s' * (len(tags) > 1)} {' '.join(tags)}"
        if tags and not ours(tags):
            why += ", not hostbox's, so it is left out of the command"
        why = f"{PULLED}, and {why}" if image in pulled else why
        loose = not tags or (image in pulled and by_pull(tags))
        rows.append(f"  {image[7:19]} {' '.join(tags) or 'untagged'}: "
                    f"{plain(said[image]).rstrip('.') if loose else why}.")  # fmt: skip
        rmi += [image] if loose else ours(tags)
    if not rows:
        return []
    go = f"these {len(rows)} images go" if len(rows) > 1 else "this image goes"
    return [
        f"Images this install's builds {how} stay on the engine:", *rows,
        f"Once nothing named above keeps them, {go}: "
        f"docker rmi --no-prune {' '.join(rmi)}" if rmi else "None carries a tag "
        "of hostbox's, so hostbox names no command for them.",
    ]  # fmt: skip


def running() -> str | None:
    """The version of the installed release this code is, or None in a checkout."""
    with suppress(*MISREAD):
        return read(Path(sys.prefix) / "release/manifest.json")["version"]


def credit(record: dict, images: list[str]) -> list[str]:
    """Images a build recorded first, kept under the release whose code built them."""
    if (version := running()) and isinstance(by := record.setdefault("by", {}), dict):
        if isinstance(mine := by.setdefault(version, []), list):
            mine += [image for image in images if image not in mine]
    return images


def upgrading(data: Path, older: str, newer: str) -> None:
    """As an upgrade begins, for a rollback; a record it cannot read stays as it is."""
    with suppress(*MISREAD), (data / ".built.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if isinstance(record := read(data / "images.json"), dict):
            record["upgrade"] = {"from": older, "to": newer}
            durable.write(data / "images.json", json.dumps(record).encode())


MISREAD = (OSError, ValueError, LookupError, TypeError, AttributeError, RecursionError)


def since(data: Path, older: str, newer: str) -> set[str] | str:
    """The images builds of `newer` recorded first, or why that cannot be told."""
    found = []
    for path in (data / "images.json", data / "built.json"):
        try:
            found.append(read(path))
        except (OSError, ValueError, RecursionError) as error:
            return f"it could not read {path}: {getattr(error, 'strerror', 0) or error}"
        if not isinstance(found[-1], dict):
            return f"{path} holds a value of another type"
    record, built = found
    mark, by = record.get("upgrade"), record.get("by", {})
    ends = [mark.get("from"), mark.get("to")] if isinstance(mark, dict) else None
    if ends != [older, newer]:
        return f"the upgrade from {older} left no mark that builds since were credited"
    gave = [isinstance(seen, dict) and seen.get("gave") for seen in built.values()]
    lists = [record.get(key, []) for key in ("images", "made", "pulled")]
    mine = [*by.values()] if isinstance(by, dict) else [None]
    for path, each in ((data / "images.json", [*lists, *mine]),
                       (data / "built.json", [gave])):  # fmt: skip
        if not all(map(strings, each)):
            return f"{path} holds a value of another type"
    return set(by.get(newer, []))


def uses(home: Path) -> list[str] | str:
    """The proxy tag the release at `home`'s files give, and its bases, or why not."""
    proxy = [*home.glob("lib/python*/site-packages/hostbox/egress/Dockerfile")]
    if len(proxy) != 1:
        return f"it found no one proxy of {home.name} in {home}"
    try:
        templates = read(home / "release/manifest.json")["templates"].values()
        found = [egress.tag(proxy[0].parent), *(t["version"] for t in templates)]
        return found if strings(found) else f"{home.name} names a version of no string"
    except MISREAD as error:
        return f"it could not read what {home.name} runs from: {error}"


def strict(docker: Callable[..., str]) -> Callable[..., str]:
    """The engine, failing as `Failed` only where it holds no such image or a removal is
    refused as something holds it; else ConnectionError, which nothing on it catches."""
    def run(*argv: str) -> str:
        try:
            said = docker(*argv)
        except Failed as why:
            if "no such image" in str(why).lower() or (
                    argv[0] == "rmi" and "conflict" in str(why)):  # fmt: skip
                raise
            raise ConnectionError(str(why)) from why
        if JSON in argv and tags_of(lambda *_: said, "") is None:
            raise ConnectionError(f"tags it cannot read: {said}")
        return said
    return run


def known(docker: Callable[..., str], *argv: str) -> str:
    """What the engine answers, or "" where it holds no such image; else unknown."""
    with suppress(Failed):
        return strict(docker)(*argv).strip()
    return ""


def lineage(docker: Callable[..., str], ref: str) -> list[str]:
    """The image `ref` names, then each parent the legacy builder linked it to."""
    chain, image = [], known(docker, *INSPECT, ref)
    while image not in ("", "<no value>", *chain):
        chain.append(image)
        image = known(docker, "image", "inspect", "--format", PARENT, image)
    return chain


def kept_since(data: Path, docker: Callable[..., str], by: str, older: str,
               made: set[str] | str, home: Path) -> list[str]:  # fmt: skip
    """After a rollback: the step images nothing holds go, and what builds of `by`
    `made` that `older` at `home` does not run from is named, where that can be told."""
    if not isinstance(made, str) and isinstance(theirs := uses(home), str):
        made = theirs
    if not isinstance(made, str):
        try:
            held = {image for ref in theirs for image in lineage(docker, ref)}
            return named(data, docker, by, older, made - held)
        except (Failed, *MISREAD) as error:
            said = getattr(error, "strerror", 0) or str(error).split(" failed: ")[-1]
            made = f"it could not read what the engine or a record holds: {plain(said)}"
    return [f"hostbox cannot tell which images {by} built, as {made}, so it names "
            f"none; a purge by {older} may leave them."]  # fmt: skip


def named(data: Path, docker: Callable[..., str], by: str, older: str,
          made: set[str]) -> list[str]:  # fmt: skip
    record, built = read(data / "images.json"), read(data / "built.json")
    tags = {image: [] for image in record.get("images", []) if image in made}
    for tag, seen in built.items():
        if seen["gave"] in made and known(docker, *INSPECT, tag) == seen["gave"]:
            tags.setdefault(seen["gave"], []).append(tag)
    ran = {i for i in tags if known(docker, "ps", "-a", "--filter", f"ancestor={i}",
           "--filter", "label=hostbox.install", "--format", "{{.Names}}")}  # fmt: skip
    left, said = unmade(data, strict(docker)), []
    for image, names in tags.items():
        if image in ran or not (names or image in left):
            continue  # an install's container runs from it, or it is gone
        repo = names[0].partition(":")[0] if names else ""
        template = repo.removeprefix("hostbox-template-")
        what = f"template {template}" if template != repo else "image"
        pulled = image in record.get("pulled", ())
        how = "Pulled by a build of" if pulled else "Built by"
        said.append(
            f"{how} {by}, and kept: {what} {image[7:19]}. The machines of {older} "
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
