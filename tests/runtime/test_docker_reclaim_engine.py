import asyncio
import os
import shutil
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

import pytest

from hostbox.runtime import base
from hostbox.runtime.docker import DockerRuntime

pytestmark = pytest.mark.docker


def docker(*argv: str) -> str:
    done = subprocess.run(["docker", *argv], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def build(made: list[str], label: str | None, tag: str, parent="scratch") -> str:
    (folder := Path(tempfile.mkdtemp())).joinpath("f").write_bytes(os.urandom(2**20))
    (folder / "Dockerfile").write_text(f"FROM {parent}\nCOPY f /f\n")
    argv = ["build", "-q", "-t", tag] + ["--label", label] * bool(label)
    made.append(digest := docker(*argv, str(folder)))
    shutil.rmtree(folder)
    return digest


def test_the_engine_removes_hostboxs_version_and_leaves_what_others_hold():
    id = f"reclaim{os.urandom(4).hex()}"
    repo, label, made = f"hostbox-template-{id}", f"hostbox.template={id}", []
    for parent in ("scratch",) * 2 + ("debian:trixie-slim",) * 2 + ("scratch",):
        digest = build(made, label, f"{repo}:x", parent)
        docker("tag", digest, f"{repo}:{digest[7:19]}")
    gone, tagged, running, stopped, newest = made
    docker("tag", newest, f"{repo}:latest")
    docker("rmi", f"{repo}:x")
    owners, containers = f"reclaim-owner-{id}:keep", [f"reclaim-{x}-{id}" for x in "rs"]
    docker("tag", tagged, owners)
    docker("run", "-d", "--name", containers[0], running, "sleep", "300")
    docker("create", "--name", containers[1], stopped, "true")
    planted = build(made, None, f"{repo}:{'0' * 12}")
    runtime = DockerRuntime("reclaim", holding=lambda x: x == id)

    def remove(digest: str) -> int:
        return asyncio.run(runtime.remove_template(id, digest))

    try:
        asyncio.run(runtime.hold_templates())  # its holder goes, or no image would
        for digest in running, stopped, tagged:  # another's: the version stays whole
            with pytest.raises(base.RuntimeUnavailable, match="stays"):
                remove(digest)
        assert remove(gone) >= 2**20
        assert remove(newest) == remove(planted) == 0
        listed = asyncio.run(runtime.list_templates())
        kept = {tagged, running, stopped, newest}
        assert {x.digest for x in listed if x.id == id} == kept
        left = docker("image", "ls", "-a", "--no-trunc", "-q").split()
        assert gone not in left and kept | {planted} <= set(left)
        for name, digest in zip(containers, (running, stopped), strict=True):
            assert docker("inspect", "-f", "{{.Image}}", name) == digest
        assert docker("inspect", "-f", "{{.State.Running}}", containers[0]) == "true"
        tags = docker("image", "inspect", "-f", "{{.RepoTags}}", owners, planted)
        mine, theirs = tags.split("\n")
        assert owners in mine and f"{repo}:{tagged[7:19]}" in mine
        assert theirs == f"[{repo}:{'0' * 12}]"
    finally:
        with suppress(AssertionError):
            held = docker("ps", "-aq", "--filter", f"label=hostbox.hold={id}").split()
            docker("rm", "-f", *containers, *held)
        for tag in (owners, f"{repo}:latest", f"{repo}:{'0' * 12}"):
            subprocess.run(["docker", "rmi", tag], capture_output=True)
        for digest in made:
            subprocess.run(["docker", "rmi", "-f", digest], capture_output=True)
