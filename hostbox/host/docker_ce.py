"""Docker CE from Docker's own signed repository, for a host with no engine whose
distribution packages none new enough, as Docker's install guide says."""

import hashlib

from hostbox.host.box import Box, Failed, put, read
from hostbox.host.checks import GUIDE

PACKAGES = ("docker-ce", "docker-ce-cli", "containerd.io")
DOWNLOAD = "https://download.docker.com/linux"
# The SHA-256 of each key file, whose fingerprint the guide gives.
KEYS = {
    "debian": "1500c1f56fa9e26b9b8f42452a553675796ade0807cdce11975eb98170b3a570",
    "rhel": "e6c650e0700b1bf4868b693b30761b926844befc8a0acb7ac0dd9b1faf1b7423",
}
FILES = {  # the repository's file, then its key's
    "debian": ("/etc/apt/sources.list.d/docker.sources",
               "/etc/apt/keyrings/docker.asc"),
    "rhel": ("/etc/yum.repos.d/docker-ce.repo",
             "/etc/pki/rpm-gpg/RPM-GPG-KEY-docker-ce"),
}  # fmt: skip
REPOSITORIES = {  # Debian 12 is the one Debian whose own engine is too old
    "debian": f"Types: deb\nURIs: {DOWNLOAD}/debian\nSuites: bookworm\n"
    "Components: stable\nSigned-By: {key}\n",
    "rhel": "[docker-ce-stable]\nname=Docker CE Stable - $basearch\n"
    f"baseurl={DOWNLOAD}/rhel/$releasever/$basearch/stable\n"
    "enabled=1\ngpgcheck=1\ngpgkey=file://{key}\n",
}
PURGE = {"debian": "apt-get purge", "rhel": "dnf remove"}


def mark(which: str) -> str:
    return f"# Added by hostbox's installer, as {GUIDE}{which}/ says.\n"


def named(which: str) -> str:
    return f"Docker's {'apt ' * (which == 'debian')}repository"


def listed(which: str) -> str:
    source, key = FILES[which]
    return (
        f"Adds {named(which)}, {source}, and its signing key, {key}, and installs "
        f"docker-ce, docker-ce-cli, and containerd.io from it, as {GUIDE}{which}/ says."
    )


def foreign(box: Box, which: str) -> str | None:
    """A file at the repository's path that hostbox did not write is the owner's,
    and so is a key there that is not the one pinned: neither is written over."""
    source, key = (box.at(x) for x in FILES[which])
    if source.exists() and not source.read_text().startswith(mark(which)):
        theirs = source
    elif key.exists() and hashlib.sha256(key.read_bytes()).hexdigest() != KEYS[which]:
        theirs = key
    else:
        return None
    return (
        f"{theirs} is there and not hostbox's: install docker-ce from it, as "
        f"{GUIDE}{which}/ says, or move it away, then run this again"
    )


def add(box: Box, which: str) -> None:
    """The key is written only once its bytes are the ones pinned."""
    url, (source, key) = f"{DOWNLOAD}/{which}/gpg", FILES[which]
    text = box.run(("curl", "-fsSL", "--retry", "3", url))
    if (got := hashlib.sha256(text.encode()).hexdigest()) != KEYS[which]:
        raise Failed(
            f"{url} is {got}, not the {KEYS[which]} this release pins, so nothing is "
            f"installed from it: install docker-ce as {GUIDE}{which}/ says, then run "
            "this again"
        )
    put(box, key, text)
    put(box, source, mark(which) + REPOSITORIES[which].format(key=key))


def left(box: Box) -> str | None:
    """What an uninstall leaves of what the install added, and how to remove it."""
    for which, (source, key) in FILES.items():
        if read(box, source).startswith(mark(which)):
            return (
                f"{named(which)} and Docker CE, which the install added, stay, since "
                f"other work may use the engine now: sudo {PURGE[which]} "
                f"{' '.join(PACKAGES)} && sudo rm {source} {key} removes them."
            )
    return None
