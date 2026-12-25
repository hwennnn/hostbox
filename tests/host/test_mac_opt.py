import hashlib
import io
import os
import plistlib
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from hostbox.host import opt
from hostbox.host.box import Failed

ROOT = Path(__file__).parents[2]
PYTHON = """#!/bin/sh
echo "$@" >>"$HOME/python"
if [ "$2" = "$FAIL" ]; then
    mkdir -p "${0%/python/bin/python3}/venv/bin"
    touch "${0%/python/bin/python3}/venv/bin/partial" "$HOME/failed"
    exit 41
fi
[ "$2" = venv ] || exit 0
mkdir -p "$4/bin"
cat >"$4/bin/hostbox" <<'END'
#!/bin/sh
echo "$@" >"$HOME/handed"
if [ -x "$HOME/rewrite" ]; then exec "$HOME/rewrite" "$0"; fi
[ "$FAIL" != host ] || { touch "$HOME/failed"; exit 41; }
END
chmod +x "$4/bin/hostbox"
"""
FAKES = {
    "launchctl": "exit 113",
    "uname": '[ "$1" = -s ] && echo Darwin || echo arm64',
    "id": "echo $UID_IS",
}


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


def install_sh(tmp_path: Path, *flags: str, uid=501, client=None, fail=""):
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
    env.update(FAIL=fail, TMPDIR=str(tmp_path))
    argv = ["sh", "-c", script, "sh", "--from", str(linux), *flags]
    return subprocess.run(
        argv, env=env, timeout=10, capture_output=True, text=True
    ), home


@pytest.mark.parametrize("flag", ["--force", "--client"])
def test_install_sh_on_a_mac_installs_the_client_under_home_and_hands_over(
    tmp_path, flag
):
    for left in ("0.9.0/venv", "lima/bin", "theirs"):
        (tmp_path / "home/.hostbox/opt" / left).mkdir(parents=True)
    done, home = install_sh(tmp_path, flag)
    assert done.returncode == 0, done.stderr
    (version,) = (home / ".hostbox/opt").glob("1.0.0.*")
    left = sorted(p.name for p in version.parent.iterdir())
    assert left == ["0.9.0", version.name, "lima", "theirs"]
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


@pytest.mark.parametrize(
    "pinned", [sha256(LIMA), "0" * 64], ids=["matching-pin", "mismatched-pin"]
)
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


@pytest.mark.parametrize(
    "fail",
    ["tar", "venv", "pip", "ln", "backup", "host", "mv", "before", "swap", "mkdir", ""],
)
def test_mac_reinstall_keeps_the_working_client_until_success(tmp_path, fail):
    home = tmp_path / "home"
    root = home / ".hostbox/opt"
    old = root / "1.0.0/venv/bin/hostbox"
    old.parent.mkdir(parents=True)
    old.write_text("#!/bin/sh\necho old\n")
    old.chmod(0o755)
    (root / "1.0.0/python/bin").mkdir(parents=True)
    (root / "1.0.0/python/bin/python3").touch(mode=0o755)
    (root / "3.0.0").symlink_to(root / "2.0.0")
    link = home / ".local/bin/hostbox"
    link.parent.mkdir(parents=True)
    link.symlink_to(old)
    for name in ("1.notes", "2.0.0"):
        (root / name).mkdir()
        (root / name / "keep").write_text("mine")
    if fail == "swap":
        stub = tmp_path / "mktemp"
        stub.write_text(
            f'#!/bin/sh\ncase "$2" in */.hostbox.XXXXXXXX) touch "$HOME/failed"; '
            f'exit 41;; esac\nexec "{shutil.which("mktemp")}" "$@"\n'
        )
        stub.chmod(0o755)
    if fail == "before":
        stub = tmp_path / "mv"
        stub.write_text('#!/bin/sh\ntouch "$HOME/failed"\nexit 41\n')
        stub.chmod(0o755)
    if fail == "backup":
        stub = tmp_path / "ln"
        stub.write_text(
            f'#!/bin/sh -e\n"{shutil.which("ln")}" "$@"\n'
            'case "$3" in */old) touch "$HOME/failed"; exit 41;; esac\n'
        )
        stub.chmod(0o755)
    if fail in ("tar", "ln", "mv", "mkdir"):
        stub = tmp_path / fail
        stub.write_text(
            f'#!/bin/sh -e\n"{shutil.which(fail)}" "$@"\n'
            'touch "$HOME/failed"\nexit 41\n'
        )
        stub.chmod(0o755)
    done, _ = install_sh(tmp_path, fail=fail)
    if fail:
        assert done.returncode and (home / "failed").exists(), done.stderr
        assert link.readlink() == old
        assert subprocess.check_output([link], timeout=5) == b"old\n"
        active = old
    else:
        assert done.returncode == 0, done.stderr
        active = link.readlink()
        assert active.is_file() and active != old and not old.exists()
    assert set(root.iterdir()) == {
        root / "1.notes",
        root / "2.0.0",
        root / "3.0.0",
        active.parents[2],
    }
    assert (root / "3.0.0").readlink() == root / "2.0.0"
    assert list(link.parent.iterdir()) == [link]
    assert not list(tmp_path.glob("hostbox.*"))
    for name in ("1.notes", "2.0.0"):
        assert (root / name / "keep").read_text() == "mine"


def test_failed_first_activation_leaves_no_dangling_link(tmp_path):
    stub = tmp_path / "mv"
    stub.write_text(f'#!/bin/sh -e\n"{shutil.which("mv")}" "$@"\nexit 41\n')
    stub.chmod(0o755)
    done, home = install_sh(tmp_path, "--client")
    assert done.returncode == 41
    assert not list((home / ".local/bin").iterdir())
    assert not list((home / ".hostbox/opt").iterdir())
    assert not list(tmp_path.glob("hostbox.*"))


def test_mac_install_refuses_an_unrelated_link_under_opt(tmp_path):
    home = tmp_path / "home"
    target = home / ".hostbox/opt/1.2.3/venv/bin/hostbox"
    target.parent.mkdir(parents=True)
    target.write_text("mine")
    link = home / ".local/bin/hostbox"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)
    done, _ = install_sh(tmp_path, "--client")
    assert done.returncode and link.readlink() == target
    assert target.read_text() == "mine"


@pytest.mark.parametrize("loaded", [False, True])
@pytest.mark.parametrize("step", ["client", "bootstrap", "activation", "unknown"])
def test_reinstall_preserves_login_item(tmp_path, monkeypatch, loaded, step):
    home = tmp_path / "home"
    old = home / ".hostbox/opt/1.0.0"
    command = old / "venv/bin/hostbox"
    interpreter = old / "venv/bin/python"
    for exe in (command, interpreter, old / "python/bin/python3"):
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("#!/bin/sh\necho old\n")
        exe.chmod(0o755)
    link = home / ".local/bin/hostbox"
    link.parent.mkdir(parents=True)
    link.symlink_to(command)
    plist = home / "Library/LaunchAgents/hostbox.plist"
    plist.parent.mkdir(parents=True)
    other = plist.with_name("other.plist")
    other.write_bytes(b"mine")
    original = plistlib.dumps(
        {"Label": "hostbox", "ProgramArguments": [str(interpreter)]}
    )
    if step != "unknown":
        plist.write_bytes(original)
    state = home / "loaded"
    if loaded:
        state.write_bytes(original)
    monkeypatch.setitem(
        FAKES,
        "launchctl",
        """
set -eu
item="$HOME/Library/LaunchAgents/hostbox.plist"
case $1 in
    print) echo "$2" >>"$HOME/checked"
           [ "$FAIL" != unknown ] || exit 77
           [ -f "$HOME/loaded" ] || exit 113 ;;
    bootout) rm "$HOME/loaded" ;;
    bootstrap)
        cp "$item" "$HOME/loaded"
        if [ "$FAIL" = bootstrap ] && grep -Fq "1.0.0." "$item"; then exit 41; fi ;;
    *) exit 42 ;;
esac
""",
    )
    rewrite = home / "rewrite"
    rewrite.write_text("""#!/bin/sh -e
item="$HOME/Library/LaunchAgents/hostbox.plist"
launchctl print gui/501/hostbox && launchctl bootout gui/501/hostbox
version=${1%/venv/bin/hostbox}
sed "s|/1[.]0[.]0/|/${version##*/}/|" "$item" > "$HOME/new.plist"
cp "$HOME/new.plist" "$item"
touch "$HOME/rewritten"
launchctl bootstrap gui/501 "$item"
""")
    rewrite.chmod(0o755)
    if step == "activation":
        monkeypatch.setitem(
            FAKES,
            "mv",
            """
case "$2" in */new) exit 41;; esac
exec /bin/mv "$@"
""",
        )
    flags = ("--client",) if step in ("client", "unknown") else ()
    done, _ = install_sh(tmp_path, *flags, fail=step)
    assert (done.returncode == 0) == bool(flags), done.stderr
    assert (home / "rewritten").exists() == (not flags)
    assert other.read_bytes() == b"mine"
    if step == "unknown":
        assert not plist.exists()
        assert (home / "checked").read_text().strip() == "gui/501/hostbox"
    else:
        assert plist.read_bytes() == original
    if not flags:
        replacement = plistlib.loads((home / "new.plist").read_bytes())
        assert replacement["ProgramArguments"] != [str(interpreter)]
    assert state.exists() == loaded
    if loaded:
        assert state.read_bytes() == original
    assert subprocess.check_output([interpreter], timeout=5) == b"old\n"
    if flags:
        assert link.readlink() != command and link.is_file()
        rewrite.chmod(0o644)
        subprocess.run(
            [link],
            env={"HOME": str(home), "FAIL": "", "PATH": f"{tmp_path}:/usr/bin:/bin"},
            check=True,
            timeout=5,
        )
    else:
        assert subprocess.check_output([link], timeout=5) == b"old\n"
        assert list(old.parent.iterdir()) == [old]
    assert list(link.parent.iterdir()) == [link]
