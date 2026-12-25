"""Verify release checksums against trusted signing keys."""

import os
import shutil
import subprocess
from pathlib import Path
from tempfile import NamedTemporaryFile

from hostbox.host.own import HOST_SIGNERS
from hostbox.host.plan import Refused
from hostbox.host.release import sha256

SIGNERS = Path(__file__).with_name("allowed_signers")
NAMESPACE = "hostbox-release"
SUMS = "SHA256SUMS"
OWNER = 0


def keys(text: str) -> list[str]:
    lines = (line.strip() for line in text.splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def host_keys(signers: Path) -> list[str]:
    """Reads the owner's file, which no release replaces, if root alone writes it."""
    try:
        file = signers.open()
    except FileNotFoundError:
        return []
    except OSError as why:
        raise Refused(f"{signers}: cannot read it: {why.strerror}") from None
    with file:
        found = os.fstat(file.fileno())
        if found.st_uid != OWNER or found.st_mode & 0o022:
            raise Refused(
                f"{signers} must be owned by root and writable by no one else,"
                " because a key in it may sign a release that runs as root"
            )
        return keys(file.read())


def listed(sums: bytes, name: str) -> str:
    for line in sums.decode(errors="replace").splitlines():
        digest, _, file = line.partition(" ")
        if file.strip().lstrip("*") == name:
            return digest.lower()
    raise Refused(f"the signed {SUMS} does not list {name}; nothing changed")


def signed_sums(sums: Path, packaged: Path, host: Path, asked: str) -> bytes:
    trusted = keys(packaged.read_text()) + host_keys(host)
    if not trusted:
        raise Refused(
            f"no release key in {packaged} or {host}, so no signature can be"
            f" checked: add the owner's key to {host}, or pass --sha256 with the"
            " tarball's SHA-256 from a source you trust. For a release you built"
            f" yourself, that is HEX here, the tarball's line in out/release/{SUMS}"
            f" where you built it: {asked} --sha256 HEX"
        )
    signature = sums.with_name(f"{SUMS}.sig")
    if not (sums.is_file() and signature.is_file()):
        raise Refused(f"no {SUMS} and {SUMS}.sig beside the tarball in {sums.parent}")
    body = sums.read_bytes()
    try:
        with NamedTemporaryFile("w") as signers:
            signers.write("".join(f"{line}\n" for line in trusted))
            signers.flush()
            check = (
                "ssh-keygen", "-Y", "verify", "-f", signers.name, "-I", NAMESPACE,
                "-n", NAMESPACE, "-s", str(signature),
            )  # fmt: skip
            done = subprocess.run(check, input=body, capture_output=True)
    except FileNotFoundError:
        raise Refused("no ssh-keygen here to check the signature") from None
    if done.returncode:
        raise Refused(
            f"{signature} is not a signature by a key in {packaged} or {host}"
        )
    return body


def found(tarball: Path) -> None:
    if not tarball.exists():
        raise Refused(f"no such file: {tarball}; --from names a release tarball")
    if not tarball.is_file():
        raise Refused(f"{tarball} is not a file; --from names a release tarball")


def kept(tarball: Path, private: Path) -> Path:
    """Copies the tarball and its sums where only root writes, before the check."""
    found(tarball)
    for name in (SUMS, f"{SUMS}.sig"):
        if (tarball.parent / name).is_file():
            shutil.copy(tarball.parent / name, private)
    return Path(shutil.copy(tarball, private))


def verify(
    tarball: Path,
    given: str | None,
    signers: Path | None = None,
    host: Path | None = None,
    asked: str = "hostbox host upgrade --from TARBALL",
) -> str:
    """Answers the tarball's SHA-256 once a signed SHA256SUMS or `given` vouches.
    `asked` is the command that asked, for the refusal to give again whole."""
    found(tarball)
    if given is None:
        packaged, host = signers or SIGNERS, host or Path(HOST_SIGNERS)
        sums = signed_sums(tarball.with_name(SUMS), packaged, host, asked)
        expected, said = listed(sums, tarball.name), f"the signed {SUMS}"
    else:
        expected, said = given.lower(), "--sha256"
    digest = sha256(tarball)
    if digest != expected:
        raise Refused(f"{tarball} does not match {said}; nothing changed")
    return digest
