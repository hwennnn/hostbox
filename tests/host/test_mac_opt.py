import hashlib
import io
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from hostbox.host import opt
from hostbox.host.box import Failed

ROOT = Path(__file__).parents[2]
PYTHON = """#!/bin/sh
echo "$@" >>"$HOME/python"
[ "$2" = venv ] || exit 0
mkdir -p "$4/bin"
printf '#!/bin/sh\\necho "$@" >"$HOME/handed"\\n' >"$4/bin/hostbox"
chmod +x "$4/bin/hostbox"
"""
FAKES = {"uname": '[ "$1" = -s ] && echo Darwin || echo arm64', "id": "echo $UID_IS"}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "self"))
    monkeypatch.setenv("PATH", os.environ["PATH"])


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def tarball_of(name: str, files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path, text in files.items():
            info = tarfile.TarInfo(f"{name}/{path}")
            info.size, info.mode = len(text), 0o755
            tar.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


def install_sh(tmp_path: Path, *flags: str, uid=501, client=None):
    (release := tmp_path / "release").mkdir()
    (linux := release / "hostbox-1.0.0-linux-arm64.tar.gz").write_bytes(b"linux")
    made = release / "hostbox-1.0.0-client-darwin-arm64.tar.gz"
    made.write_bytes(tarball_of(made.name[:-7], {"python/bin/python3": PYTHON}))
    sums = "".join(f"{sha256(f.read_bytes())}  {f.name}\n" for f in (linux, made))
    (release / "SHA256SUMS").write_text(sums)
    made.write_bytes(client or made.read_bytes())
    script = (ROOT / "install.sh").read_text().replace("@VERSION@", "1.0.0")
    script = script.replace("@SHA256@", sha256(sums.encode()))
    for name, body in FAKES.items():
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    (home := tmp_path / "home").mkdir(exist_ok=True)
    path = f"{tmp_path}:{os.environ['PATH']}"
    env = {"HOME": str(home), "UID_IS": str(uid), "PATH": path}
    argv = ["sh", "-c", script, "sh", "--from", str(linux), *flags]
    return subprocess.run(argv, env=env, capture_output=True, text=True), home


@pytest.mark.parametrize("flag", ["--force", "--client"])
def test_install_sh_on_a_mac_installs_the_client_under_home_and_hands_over(
    tmp_path, flag
):
    for left in ("0.9.0/venv", "lima/bin", "theirs"):
        (tmp_path / "home/.hostbox/opt" / left).mkdir(parents=True)
    done, home = install_sh(tmp_path, flag)
    assert done.returncode == 0, done.stderr
    version = home / ".hostbox/opt/1.0.0"
    left = sorted(p.name for p in version.parent.iterdir())
    assert left == ["1.0.0", "lima", "theirs"]
    assert os.readlink(home / ".local/bin/hostbox") == f"{version}/venv/bin/hostbox"
    assert f"add {home}/.local/bin to PATH" in done.stderr
    venv = (home / "python").read_text().splitlines()[0]
    assert venv == f"-m venv --without-pip {version}/venv"
    linux = f"{tmp_path}/release/hostbox-1.0.0-linux-arm64.tar.gz"
    handed = f"host install --from {linux} --sha256 {sha256(b'linux')} {flag}"
    if flag == "--force":
        assert (home / "handed").read_text().strip() == handed
    else:
        assert not (home / "handed").exists()


@pytest.mark.parametrize(("uid", "client"), [(0, None), (501, b"changed")])
def test_install_sh_on_a_mac_refuses_sudo_and_a_changed_client(tmp_path, uid, client):
    done, home = install_sh(tmp_path, uid=uid, client=client)
    assert done.returncode != 0
    assert not (home / ".hostbox").exists()
    assert ("without sudo" in done.stderr) == (uid == 0)


LIMA = tarball_of(".", {"bin/limactl": "#!/bin/sh\necho limactl version 2.2.1\n"})


@pytest.mark.parametrize("pinned", [sha256(LIMA), "0" * 64])
def test_lima_is_unpacked_and_put_first_on_path_only_if_it_is_the_pinned_one(pinned):
    calls = []

    def run(argv):
        calls.append(argv)
        if argv[0] != "curl":
            return subprocess.run(argv, check=True)
        Path(argv[argv.index("-o") + 1]).write_bytes(LIMA)

    if pinned != sha256(LIMA):
        with pytest.raises(Failed, match=f"not the {pinned} this release pins"):
            opt.fetch(run, pinned)
        assert [call[0] for call in calls] == ["curl"]
        assert not list((Path.home() / ".hostbox/opt").iterdir())
        return
    opt.fetch(run, pinned)
    assert calls[0][:5] == ("curl", "-fsSL", "--retry", "3", "-o")
    assert calls[0][6] == opt.URL
    said = subprocess.run(["limactl", "--version"], capture_output=True, text=True)
    assert said.stdout == "limactl version 2.2.1\n"
    assert [p.name for p in (Path.home() / ".hostbox/opt").iterdir()] == ["lima"]


def test_the_pin_is_in_the_release_manifest(tmp_path):
    (tmp_path / "hostbox-1.0.0-linux-arm64.tar.gz").write_bytes(b"linux")
    sums = ["sh", "scripts/release-sums.sh", str(tmp_path)]
    assert subprocess.run(sums, cwd=ROOT, capture_output=True).returncode == 0
    lines = (tmp_path / "SHA256SUMS").read_text().splitlines()
    assert f"{opt.SHA256}  {opt.ARCHIVE}" in lines
    assert opt.URL.endswith(f"/v{opt.VERSION}/{opt.ARCHIVE}")


def test_removing_takes_the_client_lima_and_the_link_and_nothing_else():
    home = Path.home()
    for folder in ("1.0.0/venv/bin", "0.9.1/python", "lima/bin", "theirs"):
        (home / ".hostbox/opt" / folder).mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    (home / ".local/bin/hostbox").symlink_to(
        home / ".hostbox/opt/1.0.0/venv/bin/hostbox"
    )
    (home / ".local/bin/other").symlink_to("/usr/bin/true")
    assert opt.installed()
    opt.remove()
    assert [p.name for p in (home / ".hostbox/opt").iterdir()] == ["theirs"]
    assert [p.name for p in (home / ".local/bin").iterdir()] == ["other"]
    assert not opt.installed()


def test_install_sh_on_a_mac_leaves_a_command_that_is_not_its_own(tmp_path):
    (bin := tmp_path / "home/.local/bin").mkdir(parents=True)
    (bin / "hostbox").write_text("the person's own command")
    done, home = install_sh(tmp_path, "--client")
    assert done.returncode != 0 and "is not hostbox's own" in done.stderr
    assert (bin / "hostbox").read_text() == "the person's own command"
    assert not (home / ".hostbox").exists()


@pytest.mark.parametrize("given", ["0" * 64, sha256(b"linux")])
def test_install_sh_on_a_mac_refuses_a_hash_that_is_not_the_tarballs(tmp_path, given):
    done, home = install_sh(tmp_path, "--client", "--sha256", given)
    assert (done.returncode == 0) == (given != "0" * 64), done.stderr
    assert (home / ".hostbox").exists() == (given != "0" * 64)


def test_removing_leaves_a_link_into_a_folder_it_does_not_remove():
    home = Path.home()
    for folder in ("1.0.0/venv/bin", "theirs"):
        (home / ".hostbox/opt" / folder).mkdir(parents=True)
    (home / ".local/bin").mkdir(parents=True)
    (link := home / ".local/bin/hostbox").symlink_to(home / ".hostbox/opt/theirs/x")
    opt.remove()
    assert link.is_symlink() and not (home / ".hostbox/opt/1.0.0").exists()
