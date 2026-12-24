import hashlib
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hostbox.host import signed
from hostbox.host.plan import Refused

ROOT = Path(__file__).parents[2]
NAME = "hostbox-0.2.0-linux-amd64.tar.gz"
SH = shutil.which("sh")
TOOL = pytest.mark.install
COMMANDS = ("id", "grep", "uname", "dirname", "basename", "mktemp", "rm", "sha256sum")


def keypair(folder, name="key"):
    key = folder / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", key],
        check=True,
    )  # fmt: skip
    return key


def signers_for(folder, *keys):
    path, scope = folder / "allowed_signers", f'namespaces="{signed.NAMESPACE}"'
    pubs = (key.with_suffix(".pub").read_text() for key in keys)
    lines = (f"{signed.NAMESPACE} {scope} {pub}" for pub in pubs)
    path.write_text("# a comment\n" + "".join(lines))
    return path


def sign(key, sums):
    subprocess.run(
        ["ssh-keygen", "-q", "-Y", "sign", "-f", key, "-n", signed.NAMESPACE, sums],
        check=True, capture_output=True,
    )  # fmt: skip


@pytest.fixture
def release(tmp_path):
    folder = tmp_path / "download"
    folder.mkdir()
    tarball = folder / NAME
    tarball.write_bytes(b"release")
    digest = hashlib.sha256(b"release").hexdigest()
    (folder / "SHA256SUMS").write_text(f"{digest}  {NAME}\n")
    return tarball


@pytest.fixture(autouse=True)
def no_host_file(tmp_path, monkeypatch):
    monkeypatch.setattr(signed, "HOST_SIGNERS", str(tmp_path / "no_host_file"))


@pytest.fixture
def key(tmp_path):
    return keypair(tmp_path)


@TOOL
def test_a_signed_release_verifies(tmp_path, release, key):
    sign(key, release.with_name("SHA256SUMS"))
    digest = signed.verify(release, None, signers_for(tmp_path, key))
    assert digest == hashlib.sha256(b"release").hexdigest()


@TOOL
def test_a_second_key_in_the_file_also_signs(tmp_path, release, key):
    other = keypair(tmp_path, "other")
    sign(other, release.with_name("SHA256SUMS"))
    signed.verify(release, None, signers_for(tmp_path, key, other))


SPOILS = ["tarball", "sums", "unsigned", "stranger", "unlisted"]


@TOOL
@pytest.mark.parametrize("spoil", SPOILS)
def test_a_release_that_does_not_verify_is_refused(tmp_path, release, key, spoil):
    sums = release.with_name("SHA256SUMS")
    if spoil == "unlisted":
        sums.write_text(f"{'0' * 64}  other\n")
    signer = keypair(tmp_path, "stranger") if spoil == "stranger" else key
    if spoil != "unsigned":
        sign(signer, sums)
    if spoil == "tarball":
        release.write_bytes(b"swapped")
    if spoil == "sums":
        sums.write_text(f"{hashlib.sha256(b'swapped').hexdigest()}  {NAME}\n")
    with pytest.raises(Refused):
        signed.verify(release, None, signers_for(tmp_path, key))


def test_with_no_key_a_release_is_refused_and_says_why(tmp_path, release):
    empty = tmp_path / "empty"
    empty.write_text("# no key yet\n\n")
    host = tmp_path / "absent"
    with pytest.raises(Refused, match=f"no release key in {empty} or {host}.*--sha256"):
        signed.verify(release, None, empty, host)


def test_a_release_built_here_is_told_the_whole_line_to_run(tmp_path, release):
    """No release is signed yet, so everyone who upgrades to a build reads it."""
    empty, asked = tmp_path / "empty", "sudo hostbox host upgrade --from ./x.tar.gz"
    empty.write_text("")
    with pytest.raises(Refused) as refused:
        signed.verify(release, None, empty, tmp_path / "absent", asked)
    assert str(refused.value).endswith(f"{asked} --sha256 HEX")
    assert "out/release/SHA256SUMS" in str(refused.value)


@pytest.mark.parametrize("spoil", ["owner", "group", "other", "folder"])
def test_a_host_file_root_does_not_own_alone_is_refused(
    tmp_path, release, monkeypatch, spoil
):
    host = tmp_path / "host_signers"
    host.write_text(f"{signed.NAMESPACE} ssh-ed25519 AAAA owner\n")
    host.chmod({"owner": 0o644, "group": 0o664}.get(spoil, 0o646))
    if spoil == "folder":
        host.unlink()
        host.mkdir()
    if spoil != "owner":
        monkeypatch.setattr(signed, "OWNER", os.getuid())
    with pytest.raises(Refused, match=f"{host}.*(root.*sign a release|cannot read)"):
        signed.verify(release, None, signed.SIGNERS, host)


def test_a_given_sha256_stands_in_for_the_signature(tmp_path, release):
    empty = tmp_path / "empty"
    empty.write_text("")
    digest = hashlib.sha256(b"release").hexdigest()
    assert signed.verify(release, digest.upper(), empty) == digest
    with pytest.raises(Refused, match="--sha256"):
        signed.verify(release, "0" * 64, empty)


def test_a_path_with_nothing_there_says_so(tmp_path):
    gone = tmp_path / NAME
    checks = lambda: signed.verify(gone, None), lambda: signed.kept(gone, tmp_path)
    for check in checks:
        with pytest.raises(Refused, match=f"no such file: {gone}"):
            check()


def test_an_unpacked_release_is_refused(tmp_path):
    with pytest.raises(Refused, match="tarball"):
        signed.verify(tmp_path, None)


def test_the_package_ships_the_signers_file_with_no_key():
    text = signed.SIGNERS.read_text()
    assert signed.NAMESPACE in text
    assert signed.keys(text) == []


@TOOL
def test_the_release_signs_its_sums_only_when_given_a_key(tmp_path, key):
    (tmp_path / NAME).write_bytes(b"release")
    sums = ["sh", str(ROOT / "scripts/release-sums.sh"), str(tmp_path)]
    env = {**os.environ, "HOSTBOX_RELEASE_KEY": ""}
    done = subprocess.run(sums, cwd=ROOT, env=env, capture_output=True, text=True)
    assert done.returncode == 0 and "not signed" in done.stderr
    assert not (tmp_path / "SHA256SUMS.sig").exists()
    env["HOSTBOX_RELEASE_KEY"] = str(key)
    subprocess.run(sums, cwd=ROOT, env=env, check=True, capture_output=True)
    signed.verify(tmp_path / NAME, None, signers_for(tmp_path, key))


def stubbed(folder):
    stubs, log = folder / "bin", folder / "ran"
    stubs.mkdir()
    for name in COMMANDS:
        (stubs / name).write_text(f'#!/bin/sh\necho {name} >>"{log}"\necho 0\n')
        (stubs / name).chmod(0o755)
    return {"PATH": str(stubs), "HOME": str(folder)}, log


def run_piped(script, env, folder):
    args = [SH, "-s", "--", "--from", str(folder / NAME)]
    return subprocess.run(args, input=script, env=env, cwd=folder, capture_output=True)


def test_a_truncated_install_sh_runs_nothing(tmp_path):
    (tmp_path / NAME).write_bytes(b"release")
    env, log = stubbed(tmp_path)
    script = (ROOT / "install.sh").read_bytes()
    run_piped(script, env, tmp_path)
    assert log.read_text().split()[0] == "dirname"
    log.unlink()
    cuts = range(len(script.rstrip()))
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: run_piped(script[:n], env, tmp_path), cuts))
    assert not log.exists(), log.read_text()
