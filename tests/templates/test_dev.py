import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2] / "templates"


def test_dev_is_built_on_base_with_persistent_toolchain_caches():
    source = (ROOT / "dev/Dockerfile").read_text()
    assert source.startswith("ARG HOSTBOX_BASE=hostbox-template-base\n")
    assert "\nFROM $HOSTBOX_BASE\n" in source
    profile = (ROOT / "dev/toolchains.sh").read_text()
    for name in ("CARGO_HOME", "GOPATH", "UV_CACHE_DIR", "npm_config_cache"):
        assert f"{name}=${{{name}:-/data/home/" in profile
    assert 'hostbox.min_mem_mib="1024"' in source
    assert "COPY toolchains.sh /etc/profile.d/" in source
    assert "chmod -R go-w" in source.split("FROM $HOSTBOX_BASE")[0]


@pytest.mark.parametrize("file", sorted(ROOT.rglob("Dockerfile")))
def test_debian_packages_use_the_shared_signed_snapshot(file):
    source = file.read_text()
    if file.parent.name == "base":
        assert "COPY snapshot.sh /etc/apt/" in source
        assert "RUN sh /etc/apt/snapshot.sh && apt-get update" in source
        snapshot = (ROOT / "base/snapshot.sh").read_text()
        assert len(re.findall(r"\d{8}T000000Z", snapshot)) == 1
        assert "trusted=yes" not in snapshot and "allow-unauthenticated" not in snapshot
    elif "apt-get" in source:
        if "FROM $HOSTBOX_BASE\n" not in source:
            assert "COPY base/snapshot.sh /etc/apt/" in source
            assert "RUN sh /etc/apt/snapshot.sh && apt-get update" in source
        assert "sources.list" not in source and "snapshot.debian.org" not in source


@pytest.mark.parametrize("folder", ["base", "export"])
def test_packages_the_debian_image_brought_move_with_the_pin(folder):
    text = (ROOT / folder / "Dockerfile").read_text().replace("\\\n", " ")
    source = " ".join(text.split())
    assert "apt-get update && apt-get upgrade -y && apt-get install" in source


def test_kernel_build_packages_use_the_same_snapshot():
    assert "sh /snapshot.sh\n" in (ROOT / "kernel/build.sh").read_text()
    assert "templates/base/snapshot.sh:/snapshot.sh:ro" in (
        ROOT.parent / "Makefile"
    ).read_text()


@pytest.mark.parametrize("suite", ["trixie", "trixie-updates", "trixie-security"])
def test_snapshot_refuses_older_signed_indexes(tmp_path, suite):
    script = (ROOT / "base/snapshot.sh").read_text()
    script = script.replace("/etc/apt", str(tmp_path))
    script = script.replace("/var/lib/apt/lists", str(tmp_path))
    (tmp_path / "apt.conf.d").mkdir()
    for name, date in re.findall(r"^ +([\w-]+)\) date='([^']+)';;$", script, re.M):
        index = tmp_path / f"snapshot.debian.org_test_dists_{name}_InRelease"
        index.write_text(f"Date: {date}\n")
    path = tmp_path / "snapshot.sh"
    path.write_text(script)
    subprocess.run(["sh", str(path), "verify"], check=True)
    index = tmp_path / f"snapshot.debian.org_test_dists_{suite}_InRelease"
    index.write_text("Date: Thu, 01 Jan 1970 00:00:00 UTC\n")
    assert subprocess.run(["sh", str(path), "verify"]).returncode != 0
    index.unlink()
    assert subprocess.run(["sh", str(path), "verify"]).returncode != 0


def test_no_template_needs_a_builder_that_sets_its_own_arguments():
    """A Debian or Ubuntu engine's own builder sets no TARGETARCH, so a template
    asks the image it builds in which architecture it is."""
    for file in ROOT.glob("*/Dockerfile"):
        assert "TARGETARCH" not in file.read_text(), file


UNLAUNCHED = ("rustup", "yarn", "yarnpkg", "pnpm", "pnpx")


def launcher_root(tmp_path):
    """The dev image's launcher and profile, rooted in tmp_path, run as agent,
    with a stand-in for each tool that prints the name it ran by and its
    environment."""
    def rooted(text):
        for path in ("/etc/profile.d", "/usr/local/bin", "/opt/cargo/bin"):
            text = text.replace(path, f"{tmp_path}{path}")
        return text.replace("/usr/bin/id -un", "echo agent")

    for folder in ("etc/profile.d", "usr/local/bin", "opt/cargo/bin"):
        (tmp_path / folder).mkdir(parents=True)
    profile = rooted((ROOT / "dev/toolchains.sh").read_text())
    (tmp_path / "etc/profile.d/toolchains.sh").write_text(profile)
    launcher = tmp_path / "launch"
    launcher.write_text(rooted((ROOT / "dev/launch").read_text()))
    launcher.chmod(0o755)
    stand_in = '#!/bin/sh\necho "$0"; env\n'
    for tool in UNLAUNCHED:
        hidden = tmp_path / ("opt/cargo/bin" if tool == "rustup" else "usr/local/bin")
        name = tool if tool == "rustup" else f".{tool}"
        (hidden / name).write_text(stand_in)
        (hidden / name).chmod(0o755)
        (tmp_path / "usr/local/bin" / tool).symlink_to(launcher)
    return tmp_path


@pytest.mark.parametrize("tool", UNLAUNCHED)
def test_an_argv_exec_of_each_tool_gets_the_toolchain_defaults(tmp_path, tool):
    """rustup and Corepack's four shims run through the launcher, so an exec
    with no login shell and no environment gets the same defaults as one."""
    text = (ROOT / "dev/Dockerfile").read_text()
    source = " ".join(text.replace("\\\n", " ").split())
    wrapped = re.search(r"for tool in ([^;]+); do", source).group(1).split()
    launched = wrapped + ["rustup"] * ("ln -s /usr/local/lib/hostbox-toolchain "
                                       "/usr/local/bin/rustup" in source)
    assert tool in launched
    assert "/opt/cargo/bin/rustup /usr/local/bin/" not in source

    root = launcher_root(tmp_path)
    env = {"HOME": "/data/home", "PATH": "/usr/bin:/bin"}
    out = subprocess.run([str(root / "usr/local/bin" / tool), "--version"], env=env,
                         capture_output=True, text=True, check=True).stdout.splitlines()
    assert out[0].rsplit("/", 1)[1] == (tool if tool == "rustup" else f".{tool}")
    for setting in ("RUSTUP_HOME=/opt/rustup", "CARGO_HOME=/data/home/.cargo",
                    "COREPACK_HOME=/data/home/.cache/corepack", "GOTOOLCHAIN=local"):
        assert setting in out
