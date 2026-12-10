"""The images `scripts/release.sh` puts in a release, built under names only that build
uses, in the record `template build` keeps, so no tag of the engine moves."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from hostbox.cli import template
from hostbox.dirs import dirs
from hostbox.egress import docker as egress
from hostbox.host import builds
from hostbox.host.plan import Refused
from hostbox.host.release import filled, held_ids, retag, saved_ids, shared

LOADS_AS = "hostbox-template-base:latest"  # what an install's load gives, as ever


def proxy(folder: Path, base: Path) -> None:
    """`egress.tar` in folder: the proxy's image, under the tag hostboxd runs it by,
    but the layers it shares with the archive `base`, which carries them."""
    with builds.recorded(dirs().data, "egress", template.gone) as run:
        one, here = f"hostbox-candidate-egress:{run}", egress.HERE
        try:
            label = "hostbox.egress=image"
            template.image("egress", one, label, here / "Dockerfile", here)
            with TemporaryDirectory(prefix=".save-", dir=folder) as work:
                saved = Path(work) / "egress.tar"
                template.docker("save", "-o", str(saved), one)
                with (folder / "egress.tar").open("wb") as output:
                    retag(saved, output, egress.tag(), shared(saved, base))
                with (whole := Path(work) / "whole.tar").open("wb") as output:
                    filled(folder / "egress.tar", base, output)  # as an install does
                saved_ids(whole, egress.tag())
        finally:
            template.untag(one)


def released(folder: Path, agent: Path | None = None) -> str:
    """`base.tar` and `egress.tar` in folder, and with the guest agent `base.ext4`;
    base's version."""
    with builds.recorded(dirs().data, "base", template.gone) as run:
        one, helper = f"hostbox-candidate-base:{run}", f"hostbox-export-tools:{run}"
        try:
            digest = template.build("base", run=run, keep=True)
            with TemporaryDirectory(prefix=".save-", dir=folder) as work:
                saved = Path(work) / "base.tar"
                template.docker("save", "-o", str(saved), one)
                with (folder / "base.tar").open("wb") as output:
                    retag(saved, output, LOADS_AS)
            version = digest.removeprefix("sha256:")[:12]
            held_ids(folder / "base.tar", version, whole=True)  # for either store
            if agent:
                made = template.tools(template.TEMPLATES, helper)
                template.export("base", agent, folder / "base.ext4", made, one, run)
        finally:
            template.untag(one, helper)
    proxy(folder, folder / "base.tar")
    return version


def main(argv: list[str]) -> int:
    """Base's version alone on stdout, which the export's container shares."""
    stdout = os.dup(1)
    os.dup2(2, 1)
    try:
        version = released(Path(argv[0]), Path(argv[1]) if argv[1:] else None)
    except subprocess.CalledProcessError as why:
        print(f"release: docker {why.cmd[1]} failed: {why.stderr}", file=sys.stderr)
        return 1
    except Refused as why:
        print(f"release: {why}", file=sys.stderr)
        return 1
    finally:
        os.dup2(stdout, 1)
        os.close(stdout)
    print(version)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
