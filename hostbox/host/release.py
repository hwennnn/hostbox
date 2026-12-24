"""Validate and unpack release artifacts and switch the active version."""

import csv
import hashlib
import io
import json
import os
import posixpath
import shutil
import subprocess
import sys
import tarfile
import time
import zipfile
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from os.path import lexists
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile

from hostbox import durable
from hostbox.egress import docker as egress
from hostbox.host import builds
from hostbox.host.box import Box, Failed, environment, read
from hostbox.host.own import (
    DATA,
    DATABASE,
    DONE_MARK,
    FOUND,
    INSTALL_ID,
    LABELLED,
    LINK,
    MADE_MARK,
    NEW_LINK,
    OPT,
    TEMPLATES,
    claim,
    database_id,
    foreign,
    remove,
    staged,
    write,
)
from hostbox.host.plan import Refused

SUDO_LINK = "/usr/bin/hostbox"
CONTAINERD = "io.containerd.snapshotter.v1"
STORE = ("docker", "info", "--format", "{{json .DriverStatus}}")
NO_INDEX = (
    "has no index.json, by which the containerd image store loads it: use a release "
    "built on Docker 25 or newer"
)


@dataclass(frozen=True)
class Release:
    folder: Path
    version: str
    templates: dict[str, dict[str, str]]
    vm: dict[str, dict[str, str]]
    egress: dict[str, str] = field(default_factory=dict)

    @classmethod
    def at(cls, folder: Path) -> "Release":
        manifest = json.loads((folder / "manifest.json").read_text())
        found = manifest["version"], manifest["templates"], manifest.get("vm", {})
        return cls(folder, *found, manifest.get("egress", {}))

    def ids(self, template_id: str, whole: bool = False) -> tuple[str, str | None]:
        entry = self.templates[template_id]
        return held_ids(self.folder / entry["file"], entry["version"], whole)

    def engine_version(self, template_id: str, run: Callable[[Sequence[str]], str]):
        """The template's version as the engine `run` reaches names its image, by
        that engine's image store. The manifest names it as the build's engine did."""
        classic, containerd = self.ids(template_id)
        if CONTAINERD not in run(STORE):
            return classic[:12]
        if containerd is None:
            path = self.folder / self.templates[template_id]["file"]
            raise Refused(f"{path} {NO_INDEX}")
        return containerd[:12]


def held_ids(path: Path, version: str, whole: bool = False) -> tuple[str, str | None]:
    """The two ids of the image `path` holds, one of which must be `version`, and with
    `whole` both."""
    found = saved_ids(path)
    if version not in (each[:12] for each in found if each):
        said = "which the release manifest names: use one scripts/release.sh built"
        raise Refused(f"{path} holds no image {version}, {said}")
    if whole and found[1] is None:
        raise Refused(f"{path} {NO_INDEX}")
    return found


def saved_ids(path: Path, tagged: str = "") -> tuple[str, str | None]:
    """The ids of the one image a `docker save` archive holds: its config's digest,
    from `manifest.json`, by which the classic image store names it, and the digest
    `index.json` gives, by which the containerd store does, or None where an engine
    older than 25 wrote no `index.json`. Each must hash to what the archive holds under
    it, and name one image with the same config and layers, each layer at its size;
    with `tagged`, each file a load reads tags by names that image `tagged` alone."""
    try:
        with tarfile.open(path) as archive:
            sizes = {}
            for each in archive.getmembers():  # each file by the name a loader reads
                name = each.name.removesuffix("/")
                if name != posixpath.normpath(name) or name.startswith(("/", "..")):
                    raise ValueError(f"it names {each.name!r} by an unclean path")
                if name in sizes or not (each.isfile() or each.isdir()):
                    raise ValueError(f"its member {each.name!r} is twice or not a file")
                sizes[name] = each.size

            def member(name: str) -> bytes:
                if name not in sizes or (file := archive.extractfile(name)) is None:
                    raise ValueError(f"it holds no {name}")
                return file.read()

            def blob(name: str, digest: str) -> bytes:
                data = member(name)
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError(f"{name} is not the bytes its digest names")
                return data

            def images(digest: str) -> list[dict]:
                said = json.loads(blob(f"blobs/sha256/{digest}", digest))
                if "manifests" not in said:
                    return [said]
                found = (images(each["digest"][7:]) for each in said["manifests"])
                return [image for each in found for image in each]

            entries = json.loads(member("manifest.json"))
            if len(entries) != 1:
                raise ValueError(f"manifest.json lists {len(entries)} images, not one")
            repo, tag = tagged.rpartition(":")[::2]
            if tagged and entries[0].get("RepoTags") != [tagged]:
                raise ValueError(f"manifest.json names {entries[0].get('RepoTags')}")
            if tagged and "repositories" in sizes:
                said = json.loads(member("repositories"))
                if list(said) != [repo] or list(said[repo]) != [tag]:
                    raise ValueError(f"repositories names {said}")
            config = PurePosixPath(entries[0]["Config"]).name.removesuffix(".json")
            blob(entries[0]["Config"], config)
            if "index.json" not in sizes:
                return config, None
            if json.loads(member("oci-layout")).get("imageLayoutVersion") != "1.0.0":
                raise ValueError("its oci-layout is not version 1.0.0")
            [top] = json.loads(member("index.json"))["manifests"]
            manifest = top["digest"].removeprefix("sha256:")
            said = top.get("annotations", {})
            for k, v in {"io.containerd.image.name": f"docker.io/library/{tagged}",
                         "org.opencontainers.image.ref.name": tag}.items():  # fmt: skip
                if tagged and said.get(k, v) != v:
                    raise ValueError(f"index.json names {said[k]}")
            if len(found := images(manifest)) != 1:
                raise ValueError(f"index.json names {len(found)} images, not one")
            if found[0]["config"]["digest"] != f"sha256:{config}":
                raise ValueError("index.json names a manifest of another config")
            layers = {f"blobs/sha256/{each['digest'][7:]}": each["size"]
                      for each in found[0]["layers"]}  # fmt: skip
            if list(layers) != entries[0]["Layers"]:
                raise ValueError("index.json names other layers than manifest.json")
            if wrong := [n for n, size in layers.items() if sizes.get(n) != size]:
                raise ValueError(f"it holds no {wrong[0]} at its manifest's size")
            return config, manifest
    except (OSError, tarfile.TarError, LookupError, ValueError, TypeError,
            AttributeError) as why:  # fmt: skip
        raise Refused(
            f"{path} is not one whole image whose ids match its bytes ({why}), so no "
            "engine can be told which image is the release's: use a release that "
            "scripts/release.sh built"
        ) from why


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def numbers(version: str) -> tuple[int, ...]:
    return tuple(map(int, version.split(".")))


def not_from(made: Path, source: Path) -> list[Path]:
    if not lexists(made):
        return []
    if made.is_symlink() or not made.is_dir():
        return [made]
    names = {path.relative_to(source) for path in source.rglob("*")}
    found = (path for path in made.rglob("*") if "__pycache__" not in path.parts)
    return [path for path in found if path.relative_to(made) not in names]


def unpacked(home: Path) -> bool:
    """A mark a power loss left empty or cut short does not count."""
    mark = home / DONE_MARK
    return mark.is_file() and mark.read_bytes() == f"{home.name}\n".encode()


def mark_done(home: Path) -> None:
    durable.syncfs(home)
    durable.write(home / DONE_MARK, f"{home.name}\n".encode(), 0o644)


def code(record: str) -> set[tuple[str, str]]:
    """Each file a wheel's RECORD lists in its package, by path and hash, which uv
    copies into site-packages as listed, whichever release's code unpacked it."""
    rows = csv.reader(record.splitlines())
    skipped = (".dist-info", ".data", "..")
    return {
        (row[0], row[1]) for row in rows
        if len(row) > 1 and not row[0].split("/")[0].endswith(skipped)
    }  # fmt: skip


def same_build(home: Path, release: Release) -> bool:
    kept = json.loads((home / "release/manifest.json").read_text())
    if kept != json.loads((release.folder / "manifest.json").read_text()):
        return False
    for wheel in (release.folder / "wheels").glob("hostbox-*.whl"):
        dist = "-".join(wheel.name.split("-")[:2]) + ".dist-info"
        installed = list(home.glob(f"lib/python*/site-packages/{dist}/RECORD"))
        with zipfile.ZipFile(wheel) as zipped:
            record = zipped.read(f"{dist}/RECORD").decode()
        if len(installed) != 1 or code(installed[0].read_text()) != code(record):
            return False
    return True


def check_unpacked(box: Box, release: Release) -> None:
    """A version names one build, and a folder that is not unpacked is mended. Each
    template's archive names its image on either image store."""
    for template_id in release.templates:
        release.ids(template_id, whole=True)
    home = box.at(OPT) / release.version
    if unpacked(home) and not same_build(home, release):
        raise Refused(
            f"a different build of {release.version} is already unpacked at {home}: "
            "one version is one build. Build this one under a new version and run "
            "hostbox host upgrade --from it, or hostbox host uninstall first, which "
            "keeps the data"
        )
    if not unpacked(home):
        python = not_from(home / "python", release.folder / "python")
        if strays := python + not_from(home / "release", release.folder):
            raise foreign(*strays)


def unpack(box: Box, release: Release) -> Path:
    home = box.at(OPT) / release.version
    if unpacked(home):
        return home
    if Path(sys.prefix).resolve() == home.resolve():
        # The release before marks with an empty file, then runs this from it.
        mark_done(home)
        return home
    check_unpacked(box, release)
    uv, python, kept = str(release.folder / "uv"), home / "python", home / "release"
    if not lexists(home):
        stage, whole = staged(box, release.version)
        if stage.is_symlink() or (lexists(stage) and not stage.is_dir()):
            raise foreign(stage)
        inside = stage if whole == home else stage / release.version
        inside.mkdir(parents=True, exist_ok=True)
        (inside / MADE_MARK).touch()
        durable.sync(inside)
        durable.sync(stage)
        stage.rename(whole)
        durable.sync(whole.parent)
    # uv keeps a package whose metadata is whole, so what a cut tore goes first.
    for stale in (python, kept, home / "lib"):
        shutil.rmtree(stale, ignore_errors=True)
    shutil.copytree(release.folder / "python", python, True)
    # uv's cache goes with the run's copies, on /opt's filesystem so uv still links.
    with TemporaryDirectory(dir=release.folder.parent, prefix="uv-cache.") as cache:
        made = (uv, "venv", "--allow-existing", "--cache-dir", cache, "--python")
        box.run((*made, f"{python}/bin/python3", str(home)))
        wheels = str(release.folder / "wheels")
        box.run((
            uv, "pip", "install", "--cache-dir", cache, "--python",
            f"{home}/bin/python", "--no-index", "--find-links", wheels, "hostbox",
        ))  # fmt: skip
    # Python writes what it compiles as it imports, unsynced, so all of it is here.
    compiling = (f"{home}/bin/python", "-m", "compileall", "-q", "-j0")
    box.run((*compiling, str(python / "lib"), str(home / "lib")))
    kept.mkdir()
    shutil.copy(release.folder / "manifest.json", kept)
    shutil.copytree(release.folder / "templates", kept / "templates")
    mark_done(home)
    return home


def point_link(box: Box, version: str) -> None:
    claim(box, LINK)
    link = box.at(LINK)
    target = box.at(OPT) / version / "bin/hostbox"
    if link.is_symlink() and link.readlink() == target:
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    remove(box, NEW_LINK)
    fresh = box.at(NEW_LINK)
    fresh.symlink_to(target)
    fresh.replace(link)
    durable.sync(link.parent)


def link_for_sudo(box: Box) -> None:
    """Where sudo's secure_path leaves out /usr/local/bin, as on the RHEL family,
    `sudo hostbox` finds the link in /usr/bin. One there already stays as it is."""
    try:
        path = box.run(("sudo", "-n", "printenv", "PATH")).strip().split(":")
    except Failed:
        return
    link = box.at(SUDO_LINK)
    if path == [""] or LINK.rpartition("/")[0] in path or lexists(link):
        return
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(LINK)
    durable.sync(link.parent)


def unlink_for_sudo(box: Box) -> None:
    link = box.at(SUDO_LINK)
    if link.is_symlink() and str(link.readlink()) == LINK:
        link.unlink()


def unhold(box: Box) -> None:
    """Removes this install's holders, of versions, disks, and snapshots. hostboxd
    alone makes them, and the engine refuses to remove an image a holder uses, so
    whatever changes images here, or hands the engine to another release, calls this
    first. Another install's stay: without them its disks and snapshots are unused
    volumes, and its versions unused images, that a prune deletes. So does a holder
    that names no install, which may be any install's."""
    path = box.at(DATABASE)
    ids = read(box, INSTALL_ID).strip(), path.is_file() and database_id(path)
    ours = set(filter(None, ids))
    listing = ("docker", "ps", "-a", "--filter", "label=hostbox.hold", "--format",
               '{{.Names}}\t{{.Label "hostbox.install"}}')  # fmt: skip
    rows = (row.partition("\t") for row in box.run(listing).splitlines())
    found = [name for name, _, owner in rows if owner in ours]
    if found:
        box.run(("docker", "rm", "--force", "--volumes", *found))


def keep_tags(box: Box, template_id: str) -> None:
    """Gives each version the host holds a tag of its own, before `latest` moves off
    one. A version that cannot be tagged stops the caller: with no tag left it is not
    listed, and on the containerd image store it is gone."""
    repo = f"hostbox-template-{template_id}"
    for kept in box.at(f"{TEMPLATES}/{template_id}").glob("[!.]*"):
        if box.asks("docker", "image", "inspect", kept.name):
            box.run(("docker", "tag", kept.name, f"{repo}:{kept.name}"))
        else:  # No image only if the engine answered.
            box.run(("docker", "version"))


def found_before(box: Box) -> dict[str, dict]:
    return json.loads(read(box, FOUND) or "{}")


def repo_tags(box: Box, template_id: str) -> dict[str, str]:
    """Each id in the short form a release's manifest names a version by."""
    listing = box.run((
        "docker", "image", "ls", "--format", "{{.Tag}} {{.ID}}",
        f"hostbox-template-{template_id}",
    ))  # fmt: skip
    pairs = (line.split() for line in listing.splitlines())
    return dict(pair for pair in pairs if len(pair) == 2 and pair[0] != "<none>")


def kept_before(box: Box, template_id: str) -> tuple[dict[str, str], set[str]]:
    """The tags of a template's repository, and the images, that the engine held
    before this install loaded that template, which neither a prune nor a purge
    removes. An install from before the record knows of none."""
    seen = found_before(box).get(template_id, {"tags": {}, "images": {}})
    held = {image for image, there in seen["images"].items() if there}
    return seen["tags"], held | set(seen["tags"].values())


def note_engine(box: Box) -> None:
    """Before this install's first load, the images with hostbox's label that the
    engine holds, written once. One whose first load came first never has it."""
    loaded = lexists(box.at(FOUND)) or any(box.at(TEMPLATES).glob("*/[!.]*"))
    if loaded or lexists(box.at(LABELLED)):
        return
    rows = box.run(("docker", *builds.LISTED)).splitlines()
    images = sorted({row.split()[0] for row in rows if row.strip()})
    write(box, LABELLED, json.dumps({"images": images}))


def labelled_before(box: Box) -> set[str] | None:
    """What `note_engine` found, or None where no record says."""
    record = json.loads(read(box, LABELLED) or "null")
    return None if record is None else set(record["images"])


def note_found(box: Box, template_id: str, version: str) -> None:
    found = found_before(box)
    seen = found.get(template_id)
    if seen is None:
        if any(box.at(f"{TEMPLATES}/{template_id}").glob("[!.]*")):
            return
        seen = found[template_id] = {"tags": repo_tags(box, template_id), "images": {}}
    elif version in seen["images"]:
        return
    # Written before the load, so a rerun after a kill knows the load was its own.
    seen["images"][version] = box.asks("docker", "image", "inspect", version)
    write(box, FOUND, json.dumps(found))


def add_template(
    box: Box, home: Path, release: Release, template_id: str, named: str = ""
) -> None:
    entry = release.templates.get(template_id)
    if entry is None:
        raise Refused(f"this release has no template {template_id}")
    source = home / "release" / entry["file"]
    if sha256(source) != entry["sha256"]:
        raise Refused(f"{source} does not match the release manifest")
    version = release.engine_version(template_id, box.run)
    unhold(box)
    marker = f"{TEMPLATES}/{template_id}/{version}"
    if box.at(marker).exists() and box.asks("docker", "image", "inspect", version):
        # The tag an installed `template build` builds on, put back if it moved.
        tag = f"hostbox-template-{template_id}:{version}"
        try:
            ids = box.run(("docker", "image", "inspect", "-f", "{{.Id}}", version, tag))
            moved = len(set(ids.split())) > 1
        except Failed:
            moved = True
        if moved:
            box.run(("docker", "tag", version, tag))
        return
    # A load moves the tag `latest`, and a version with no tag left is not listed,
    # and on the containerd image store is gone, while a machine or snapshot names it.
    repo = f"hostbox-template-{template_id}"
    note_engine(box)
    note_found(box, template_id, version)
    keep_tags(box, template_id)
    if named:
        load_as(source, named)
    else:
        box.run(("docker", "load", "-i", str(source)))
    box.run(("docker", "tag", version, f"{repo}:{version}"))
    write(box, marker, f"{entry['sha256']}\n")


def proxy_tag(release: Release) -> str:
    """The tag `hostboxd` runs the proxy by, from its files in the release's wheel."""
    wheels = [*release.folder.glob("wheels/hostbox-*.whl")]
    no = f"release {release.version} carries no proxy: use one scripts/release.sh built"
    with TemporaryDirectory(prefix="hostbox-egress-") as work:
        try:
            with zipfile.ZipFile(wheels[0] if len(wheels) == 1 else "") as zipped:
                for name in zipped.namelist():
                    path = PurePosixPath(name)
                    if path.parent.as_posix() == "hostbox/egress":
                        (Path(work) / path.name).write_bytes(zipped.read(name))
            return egress.tag(Path(work))
        except (OSError, zipfile.BadZipFile) as why:
            raise Refused(f"{no} ({why})") from why


def check_proxy(release: Release, work: Path | None = None) -> str:
    """The proxy's tag, once the release's entry names it, both archives match the
    manifest, and the one a load reads, `egress.tar` with the layers it leaves to base
    filled in, holds one image under that tag alone; that archive is left in `work`."""
    entry, use = release.egress, "use one scripts/release.sh built"
    if not entry or "base" not in release.templates:
        raise Refused(f"release {release.version} carries no proxy image: {use}")
    source, tag = release.folder / entry["file"], proxy_tag(release)
    if entry["tag"] != tag:
        runs = f"not {tag}, which this release runs"
        raise Refused(f"{source} holds the proxy image {entry['tag']}, {runs}")
    base = release.folder / release.templates["base"]["file"]
    for path, sum in ((source, entry["sha256"]),
                      (base, release.templates["base"]["sha256"])):  # fmt: skip
        if sha256(path) != sum:
            raise Refused(f"{path} does not match the release manifest")
    with TemporaryDirectory(prefix="hostbox-egress-") as scratch:
        with (whole := Path(work or scratch) / "egress.tar").open("wb") as output:
            try:
                filled(source, base, output)
            except (OSError, tarfile.TarError, LookupError, ValueError) as why:
                said = f"{source} is not whole with {base.name} ({why}): {use}"
                raise Refused(said) from why
        saved_ids(whole, tag)
    return tag


def add_proxy(box: Box, release: Release) -> None:
    """The egress proxy's image the release carries, unless the engine holds its tag,
    recorded for the purge as `hostboxd` records one it builds: a load that gave the
    tag no image leaves no claim on one the owner puts there later."""
    if box.asks("docker", "image", "inspect", proxy_tag(release)):
        return  # the install or upgrade checked the release before it changed a thing
    with TemporaryDirectory(prefix="hostbox-egress-") as work:
        tag = check_proxy(release, Path(work))
        listed = box.run(("docker", "image", "ls", "-a", "-q", "--no-trunc")).split()
        builds.proxy_image(box.at(DATA), tag, listed)
        try:
            box.run(("docker", "load", "-i", f"{work}/egress.tar"))
        finally:  # only an engine that says the tag has no image clears the claim
            try:
                loaded = [box.run(("docker", *builds.INSPECT, tag)).strip()]
            except Failed as why:
                loaded = [] if "No such image" in str(why) else None
            if loaded is not None:  # else hostboxd records it once the engine answers
                builds.proxy_image(box.at(DATA), tag, None, loaded)


def layers(archive: tarfile.TarFile) -> list[str]:
    return json.load(archive.extractfile("manifest.json"))[0].get("Layers", [])


def shared(saved: Path, base: Path) -> frozenset[str]:
    """The proxy's layers base's archive holds too, by digest, so the same bytes."""
    with tarfile.open(saved) as proxy, tarfile.open(base) as other:
        return frozenset(layers(proxy)) & frozenset(other.getnames())


def filled(source: Path, base: Path, output) -> None:
    """The proxy's archive whole: with each layer it names and leaves out, which the
    release left for base's archive to carry, from there."""
    with tarfile.open(source) as proxy, tarfile.open(fileobj=output, mode="w") as made:
        for member in proxy.getmembers():
            made.addfile(member, proxy.extractfile(member) if member.isfile() else None)
        if missing := [x for x in layers(proxy) if x not in proxy.getnames()]:
            with tarfile.open(base) as other:
                for member in map(other.getmember, missing):
                    made.addfile(member, other.extractfile(member))


def load_as(source: Path, name: str) -> None:
    """The archive loaded as `name` alone, from a copy streamed to the engine, so the
    tag it names, `latest`, never moves, however the load ends."""
    argv = ["docker", "load"]
    pipe, quiet = subprocess.PIPE, subprocess.DEVNULL
    with TemporaryFile() as said:
        with subprocess.Popen(argv, stdin=pipe, stdout=quiet, stderr=said,
                              env=environment(argv)) as child:  # fmt: skip
            with suppress(BrokenPipeError), child.stdin:
                retag(source, child.stdin, name)
        said.seek(0)
        if child.returncode:
            raise Failed(f"docker load failed: {said.read().decode().strip()}")


def retag(saved: Path, output, name: str, leave: frozenset = frozenset()) -> None:
    """The saved image named `name` in each file of the archive that names it, with
    its members sorted and timeless, so one image is one tar, byte for byte, but those
    named in `leave`."""
    with tarfile.open(saved) as source, tarfile.open(fileobj=output, mode="w|") as made:
        for member in sorted(source.getmembers(), key=lambda m: m.name):
            if member.name in leave:
                continue
            data = source.extractfile(member) if member.isfile() else None
            if data and member.name in ("manifest.json", "repositories", "index.json"):
                found = renamed(member.name, json.load(data), name)
                text = json.dumps(found, separators=(",", ":")).encode()
                member.size, data = len(text), io.BytesIO(text)
            member.mtime = member.uid = member.gid = 0
            member.uname = member.gname = ""
            made.addfile(member, data)


def renamed(file: str, found, name: str):
    """The classic store loads by `manifest.json`, containerd's by `index.json`."""
    repo, tag = name.rsplit(":", 1)
    if file == "manifest.json":
        return [entry | {"RepoTags": [name]} for entry in found]
    if file == "repositories":
        [layer] = [layer for tags in found.values() for layer in tags.values()]
        return {repo: {tag: layer}}
    names = {"io.containerd.image.name": f"docker.io/library/{name}"}
    names["org.opencontainers.image.ref.name"] = tag
    for entry in found.get("manifests", []):
        said = entry.get("annotations", {})
        said |= {key: value for key, value in names.items() if key in said}
    return found


def add_vm(box: Box, home: Path, release: Release) -> None:
    """Firecracker and the jailer beside hostbox, and the kernel and the base rootfs
    where the runtime looks for them."""
    kernel, rootfs = vm_places(box, release)
    for place in (kernel, rootfs):
        claim(box, place)
    for name, target, mode in (
        ("firecracker", home / "bin/firecracker", 0o755),
        ("jailer", home / "bin/jailer", 0o755),
        ("kernel", box.at(kernel), 0o644),
        ("rootfs", box.at(rootfs), 0o644),
    ):
        if target.is_file() and sha256(target) == release.vm[name]["sha256"]:
            continue
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        fresh = target.with_name(f".{target.name}.new")
        shutil.copyfile(release.folder / release.vm[name]["file"], fresh)
        if sha256(fresh) != release.vm[name]["sha256"]:
            fresh.unlink()
            file = release.vm[name]["file"]
            raise Refused(f"{file} does not match the release manifest")
        fresh.chmod(mode)
        durable.sync(fresh)
        fresh.replace(target)
        durable.sync(target.parent)
    make_newest(box, release)


def vm_places(box: Box, release: Release) -> tuple[str, str]:
    rootfs = f"{TEMPLATES}/base-{release.vm['rootfs']['sha256']}.ext4"
    return kernel_place(box, release), rootfs


def kernel_place(box: Box, release: Release) -> str:
    """Where the manifest names it, or, where another build of that kernel version holds
    the name, as the release before may, beside it by its digest's first 12 characters,
    so that a rollback still boots its own."""
    entry = release.vm["kernel"]
    named = f"{TEMPLATES}/{PurePosixPath(entry['file']).name}"
    places = (named, f"{named}-{entry['sha256'][:12]}")
    for place in places:
        if (path := box.at(place)).is_file() and sha256(path) == entry["sha256"]:
            return place
    return places[box.at(named).exists()]


def make_newest(box: Box, release: Release) -> None:
    """The runtime boots the newest kernel and gives a create the newest base root, by
    mtime, so the release that runs has its own, after a rollback or an upgrade again
    to a release whose files the host still holds. A rerun finds them so, and changes
    nothing."""
    for place in vm_places(box, release) if release.vm else ():
        if not (path := box.at(place)).is_file():
            continue
        kind, mtime = path.name.split("-")[0], path.stat().st_mtime_ns
        others = [other for other in path.parent.glob(f"{kind}-*") if other != path]
        latest = max((other.stat().st_mtime_ns for other in others), default=0)
        if latest >= mtime:
            # A whole second past the latest, which a clock set back may date ahead
            # of now, so no file system's coarser times tie the two.
            after = max(time.time_ns(), latest + 10**9)
            os.utime(path, ns=(after, after))
            durable.sync(path)


def add_rootfs(box: Box, template_id: str, made: Path) -> str:
    """A root `template build` exported on Firecracker, named as the runtime lists."""
    digest = sha256(made)
    place = f"{TEMPLATES}/{template_id}-{digest}.ext4"
    claim(box, place)
    made.chmod(0o644)
    durable.sync(made)
    if (hosts := made.with_suffix(".hosts")).is_file():  # first, so a root has them
        claim(box, beside := f"{TEMPLATES}/{template_id}-{digest}.hosts")
        hosts.chmod(0o644)
        durable.sync(hosts)
        hosts.replace(box.at(beside))
    made.replace(box.at(place))
    durable.sync(box.at(TEMPLATES))
    return digest
