"""The images `scripts/release.sh` puts in a release, built under names only that build
uses, in the record `template build` keeps, so no tag of the engine moves."""

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

from hostbox.cli import template
from hostbox.dirs import dirs
from hostbox.host import builds

LOADS_AS = "hostbox-template-base:latest"  # what an install's load gives, as ever


def released(folder: Path, agent: Path | None = None) -> str:
    """`base.tar` in folder, and with the guest agent `base.ext4`; base's version."""
    with builds.recorded(dirs().data, "base", template.gone) as run:
        one, helper = f"hostbox-candidate-base:{run}", f"hostbox-export-tools:{run}"
        try:
            digest = template.build("base", run=run, keep=True)
            with TemporaryDirectory(prefix=".save-", dir=folder) as work:
                saved = Path(work) / "base.tar"
                template.docker("save", "-o", str(saved), one)
                retag(saved, folder / "base.tar", LOADS_AS)
            if agent:
                made = template.tools(template.TEMPLATES, helper)
                template.export("base", agent, folder / "base.ext4", made, one, run)
        finally:
            template.untag(one, helper)
    return digest.removeprefix("sha256:")[:12]


def retag(saved: Path, output: Path, name: str) -> None:
    """The saved image named `name` in each file of the archive that names it, with
    its members sorted and timeless, so one image is one tar, byte for byte."""
    with tarfile.open(saved) as source, tarfile.open(output, "w") as made:
        for member in sorted(source.getmembers(), key=lambda m: m.name):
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


def main(argv: list[str]) -> int:
    """Base's version alone on stdout, which the export's container shares."""
    stdout = os.dup(1)
    os.dup2(2, 1)
    try:
        version = released(Path(argv[0]), Path(argv[1]) if argv[1:] else None)
    except subprocess.CalledProcessError as why:
        print(f"release: docker {why.cmd[1]} failed: {why.stderr}", file=sys.stderr)
        return 1
    finally:
        os.dup2(stdout, 1)
        os.close(stdout)
    print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
