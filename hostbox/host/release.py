import hashlib
import json
import shutil
from dataclasses import dataclass
from os.path import lexists
from pathlib import Path, PurePosixPath

from hostbox.host.box import Box
from hostbox.host.own import (
    DONE_MARK,
    LINK,
    MADE_MARK,
    NEW_LINK,
    OPT,
    TEMPLATES,
    claim,
    foreign,
    remove,
    write,
)
from hostbox.host.plan import Refused


@dataclass(frozen=True)
class Release:
    folder: Path
    version: str
    templates: dict[str, dict[str, str]]
    vm: dict[str, dict[str, str]]

    @classmethod
    def at(cls, folder: Path) -> "Release":
        manifest = json.loads((folder / "manifest.json").read_text())
        found = manifest["version"], manifest["templates"], manifest.get("vm", {})
        return cls(folder, *found)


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


def check_unfinished(box: Box, release: Release) -> None:
    home = box.at(OPT) / release.version
    if not (home / DONE_MARK).exists():
        python = not_from(home / "python", release.folder / "python")
        if strays := python + not_from(home / "release", release.folder):
            raise foreign(*strays)


def unpack(box: Box, release: Release) -> Path:
    home = box.at(OPT) / release.version
    if (home / DONE_MARK).exists():
        return home
    check_unfinished(box, release)
    uv, python, kept = str(release.folder / "uv"), home / "python", home / "release"
    home.mkdir(parents=True, exist_ok=True)
    (home / MADE_MARK).touch()
    shutil.rmtree(python, ignore_errors=True)
    shutil.rmtree(kept, ignore_errors=True)
    shutil.copytree(release.folder / "python", python, True)
    made = (uv, "venv", "--allow-existing", "--python", f"{python}/bin/python3")
    box.run((*made, str(home)))
    wheels = str(release.folder / "wheels")
    box.run((
        uv, "pip", "install", "--python", f"{home}/bin/python", "--no-index",
        "--find-links", wheels, "hostbox",
    ))  # fmt: skip
    kept.mkdir()
    shutil.copy(release.folder / "manifest.json", kept)
    shutil.copytree(release.folder / "templates", kept / "templates")
    (home / DONE_MARK).touch()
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


def holder_name(template_id: str, version: str) -> str:
    return f"hostbox-hold-{template_id}-{version}"


def hold_argv(template_id: str, version: str) -> tuple[str, ...]:
    """A container made from a version's own tag and never started. A prune of unused
    images, or a cleanup that removes each image no container uses, then leaves the
    version that a stopped machine or a snapshot still needs."""
    name, image = holder_name(template_id, version), f"hostbox-template-{template_id}"
    return (
        "create", "--pull", "never", "--network", "none", "--name", name,
        "--label", f"hostbox.hold={template_id}",
        "--entrypoint", "/usr/local/bin/hostbox-init", f"{image}:{version}",
    )  # fmt: skip


def hold(box: Box, template_id: str, version: str) -> None:
    name = holder_name(template_id, version)
    if not box.asks("docker", "container", "inspect", name):
        box.run(("docker", *hold_argv(template_id, version)))


def unhold(box: Box) -> None:
    """Removes every holder, found by its label wherever it was made."""
    listing = ("docker", "ps", "-a", "--filter", "label=hostbox.hold")
    if found := box.run((*listing, "--format", "{{.Names}}")).split():
        box.run(("docker", "rm", "--volumes", *found))


def keep_tags(box: Box, template_id: str) -> None:
    """Gives each version the host holds a tag of its own, before `latest` moves off
    one. A version that cannot be tagged stops the caller: with no tag left it is not
    listed, and on the containerd image store it is gone."""
    repo = f"hostbox-template-{template_id}"
    for kept in box.at(f"{TEMPLATES}/{template_id}").glob("[!.]*"):
        if box.asks("docker", "image", "inspect", kept.name):
            box.run(("docker", "tag", kept.name, f"{repo}:{kept.name}"))
            hold(box, template_id, kept.name)
        else:  # No image only if the engine answered.
            box.run(("docker", "version"))


def add_template(box: Box, home: Path, release: Release, template_id: str) -> None:
    entry = release.templates.get(template_id)
    if entry is None:
        raise Refused(f"this release has no template {template_id}")
    source = home / "release" / entry["file"]
    if sha256(source) != entry["sha256"]:
        raise Refused(f"{source} does not match the release manifest")
    marker = f"{TEMPLATES}/{template_id}/{entry['version']}"
    if box.at(marker).exists() and box.asks(
        "docker", "image", "inspect", entry["version"]
    ):
        hold(box, template_id, entry["version"])
        return
    # A load moves the tag `latest`, and a version with no tag left is not listed,
    # and on the containerd image store is gone, while a machine or snapshot names it.
    repo = f"hostbox-template-{template_id}"
    keep_tags(box, template_id)
    box.run(("docker", "load", "-i", str(source)))
    box.run(("docker", "tag", entry["version"], f"{repo}:{entry['version']}"))
    hold(box, template_id, entry["version"])
    write(box, marker, f"{entry['sha256']}\n")


def add_vm(box: Box, home: Path, release: Release) -> None:
    """Firecracker and the jailer beside hostbox, and the kernel and the base rootfs
    where the runtime looks for them."""
    kernel = f"{TEMPLATES}/{PurePosixPath(release.vm['kernel']['file']).name}"
    rootfs = f"{TEMPLATES}/base-{release.vm['rootfs']['sha256']}.ext4"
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
        fresh.replace(target)
