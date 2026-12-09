import os
import re
import shlex
import subprocess
import tarfile
import tomllib

from repo_docs import ROOT

DIGEST = re.compile(r"[^@\s]+@sha256:[0-9a-f]{64}")
COMMIT = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\S+")
IMAGE_REF = re.compile(r"^(?:FROM\s+(\S+)(?:\s+AS\s+(\S+))?|COPY\s+--from=(\S+))", re.M)
USES = re.compile(r"^[ -]*uses:\s*(.*)$", re.MULTILINE)
SHA256 = re.compile(r"[0-9a-f]{64}")
CHECK = ROOT / ".github/workflows/check.yml"
RELEASE = ROOT / "scripts/release.sh"
BARE_UV = re.compile(r"(?:^|[\s(\"])uvx?\s", re.MULTILINE)


def dockerfile_images():
    proxy = ROOT / "hostbox/egress/Dockerfile"
    for path in [*sorted((ROOT / "templates").glob("*/Dockerfile")), proxy]:
        stages, text = set(), path.read_text()
        defaults = dict(re.findall(r"^ARG (\w+)=(\S+)", text, re.M))
        for match in IMAGE_REF.finditer(text):
            image = match[1] or match[3]
            image = defaults.get(image.strip("${}"), image)  # an ARG's default
            if image not in stages:
                yield image
            if match[2]:
                stages.add(match[2])


def make_images():
    recipes = (ROOT / "Makefile").read_text().replace("\\\n", " ")
    for line in recipes.splitlines():
        if "docker run" not in line:
            continue
        words = iter(shlex.split(line.split("docker run", 1)[1]))
        for word in words:
            if word in ("-v", "--label"):
                next(words)
            elif not word.startswith("-"):
                yield word
                break


def pin():
    lines = (ROOT / "templates/firecracker/pin").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


def test_every_image_has_a_digest():
    built, kernel = list(dockerfile_images()), list(make_images())
    assert len(built) >= 4
    assert len(kernel) == 1
    for image in built + kernel:
        own = image.removeprefix("hostbox-template-")
        if own != image and (ROOT / "templates" / own / "Dockerfile").is_file():
            continue  # built here from a Dockerfile this test checks
        assert DIGEST.fullmatch(image), image


def test_every_action_is_a_commit():
    lines = []
    for workflow in (ROOT / ".github/workflows").glob("*.yml"):
        lines += USES.findall(workflow.read_text())
    assert lines
    for line in lines:
        if line.startswith("./.github/workflows/"):
            assert (ROOT / line).is_file(), line
            continue
        assert COMMIT.fullmatch(line), line


def test_firecracker_has_a_checked_in_sha256():
    values = pin()
    assert re.fullmatch(r"v\d+\.\d+\.\d+", values["FIRECRACKER_VERSION"])
    assert SHA256.fullmatch(values["FIRECRACKER_SHA256_x86_64"])
    assert SHA256.fullmatch(values["FIRECRACKER_SHA256_aarch64"])
    check = CHECK.read_text()
    assert ". templates/firecracker/pin" in check
    assert '"$FIRECRACKER_SHA256_x86_64  ' in check
    assert ".sha256.txt" not in check
    script = RELEASE.read_text()
    assert '"FIRECRACKER_SHA256_$(uname -m)" firecracker)' in script
    assert 'sed -n "s/^$1=//p" "templates/$2/pin"' in script


def test_the_release_build_requires_hashes():
    script = RELEASE.read_text()
    assert "--no-hashes" not in script
    assert "--require-hashes" in script
    assert "--only-binary :all:" in script
    assert re.search(r"^uv_version=\d+\.\d+\.\d+$", script, re.MULTILINE)
    for arch in ("x86_64", "aarch64"):
        assert re.search(rf"{arch}\) uv_sha256={SHA256.pattern} ;;", script)
    assert script.index("sha256sum --check") < script.index("tar -xzf")
    assert "command -v uv" not in script
    assert not BARE_UV.search(script), BARE_UV.search(script)


def test_a_download_that_is_not_the_pinned_uv_stops_the_release(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "uv").write_text("tampered\n")
    with tarfile.open(tmp_path / "uv.tar.gz", "w:gz") as tampered:
        tampered.add(bin_dir / "uv", arcname="uv-x86_64-unknown-linux-gnu/uv")
    for name, body in (
        ("uname", "echo x86_64"),
        ("curl", f'while [ "$1" != -o ]; do shift; done\ncp {tmp_path}/uv.tar.gz "$2"'),
    ):
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    (tmp_path / "pyproject.toml").write_text('version = "0.0.0"\n')
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    env["HOSTBOX_RELEASE_TREE"] = "1"  # a folder that is not a checkout
    env["HOSTBOX_OLD_SNAPSHOT"] = "1"  # the pin's age is test_snapshot_pin's
    done = subprocess.run(
        ["sh", str(RELEASE)], cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert done.returncode != 0
    assert (tmp_path / "out/release/download").is_dir()
    assert not (tmp_path / "out/release/download/uv").exists()


def test_the_pinned_uv_carries_the_build_backend():
    pinned = re.search(r"^uv_version=(\d+)\.(\d+)\.", RELEASE.read_text(), re.MULTILINE)
    major, minor = pinned.groups()
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    requires = pyproject["build-system"]["requires"]
    assert requires == [f"uv_build>={major}.{minor},<{major}.{int(minor) + 1}"]
