import hashlib
import json
import shutil
from dataclasses import dataclass
from os.path import lexists
from pathlib import Path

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

    @classmethod
    def at(cls, folder: Path) -> "Release":
        manifest = json.loads((folder / "manifest.json").read_text())
        return cls(folder, manifest["version"], manifest["templates"])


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
        return
    box.run(("docker", "load", "-i", str(source)))
    write(box, marker, f"{entry['sha256']}\n")
