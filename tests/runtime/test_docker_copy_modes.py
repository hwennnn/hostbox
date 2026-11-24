"""The copy helper on the engine's own Linux: what a chown does to a mode is the
kernel's, so no stand-in shows it."""

import asyncio
import subprocess
import uuid

import pytest

from hostbox.runtime.docker import INSTALL, DockerRuntime

pytestmark = pytest.mark.docker

GUEST, OTHER = 200000, 201000
MADE = (
    "cd /d && touch u g p r && mkdir s && chown {0}:{0} u g p s && chown {1} r && "
    "chmod 4755 u r && chmod 2755 g && chmod 644 p && chmod 2775 s"
)


def docker(*argv: str) -> str:
    return subprocess.run(
        ["docker", *argv], check=True, capture_output=True, text=True
    ).stdout


def modes(image: str, volume: str) -> dict[str, str]:
    said = docker(
        "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "sh",
        "-v", f"{volume}:/d:ro", image, "-c", "cd /d && stat -c '%n %a %u:%g' *",
    )  # fmt: skip
    return dict(line.split(" ", 1) for line in said.splitlines())


def test_setuid_and_setgid_bits_survive_a_copy_to_another_range_and_a_move():
    install = f"test-{uuid.uuid4().hex[:8]}"
    runtime = DockerRuntime(install)
    templates = asyncio.run(runtime.list_templates())
    if not templates:
        pytest.skip("no template to run the helper in: hostbox template build base")
    image = templates[0].digest
    saved, restored, moved = (f"hostbox-{kind}-{install}" for kind in "srm")
    try:
        for name in (saved, restored, moved):
            docker("volume", "create", "--label", f"{INSTALL}={install}", name)
        docker(
            "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "sh",
            "-v", f"{saved}:/d", image, "-c", MADE.format(GUEST, 0),
        )  # fmt: skip
        assert asyncio.run(runtime._copy(saved, restored, (GUEST, OTHER))) > 0
        assert modes(image, restored) == {
            "u": f"4755 {OTHER}:{OTHER}", "g": f"2755 {OTHER}:{OTHER}",
            "p": f"644 {OTHER}:{OTHER}", "s": f"2775 {OTHER}:{OTHER}",
            "r": "4755 0:0",
        }  # fmt: skip
        asyncio.run(runtime._copy(saved, moved, (GUEST, GUEST)))
        asyncio.run(runtime._same(saved, moved))
        assert modes(image, moved) == modes(image, saved)
    finally:
        subprocess.run(["docker", "volume", "rm", saved, restored, moved],
                       capture_output=True)  # fmt: skip
