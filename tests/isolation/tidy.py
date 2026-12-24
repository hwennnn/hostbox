import errno
import subprocess
import warnings
from pathlib import Path
from time import monotonic, sleep

from hostbox.runtime import uid_claims
from hostbox.runtime.microvm_net import NETNS_FOLDER, self_bound

NETNS, MOUNTINFO = Path(NETNS_FOLDER), Path("/proc/self/mountinfo")


def docker(*argv, run=subprocess.run):
    """A missing image is expected. Failed container removal must be visible."""
    done = run(["docker", *argv], capture_output=True, text=True, timeout=30)
    missing = argv[0] == "image" and "No such image" in done.stderr
    if done.returncode and argv[0] != "rmi" and not missing:
        raise RuntimeError(f"docker {argv[0]} failed: {done.stderr.strip()}")
    return done.stdout


def forget_template(name, tag, run=docker, seconds=60, tick=0.5):
    """An installed hostboxd holds every tagged template, and puts a holder back
    while the tag stays, so the tag goes first. Then the holders and the image."""
    found = run("image", "inspect", "--format", "{{.Id}}", tag).strip()
    run("rmi", "-f", tag)
    holders = f"label=hostbox.hold={name}"
    ends = monotonic() + seconds
    while True:
        if held := run("ps", "-aq", "--filter", holders).split():
            run("rm", "-f", *held)
        if found and run("image", "inspect", "--format", "{{.Id}}", found).strip():
            run("rmi", found)
        left = run("ps", "-aq", "--filter", holders).split()
        if found and run("image", "inspect", "--format", "{{.Id}}", found).strip():
            left.append(found)
        if not left:
            return
        if monotonic() > ends:
            raise AssertionError(f"the engine kept what the suite made: {left}")
        sleep(tick)


def stop_rig(rig):
    rig.stop()
    if rig.process is None or rig.process.poll() is None:
        raise RuntimeError("cannot verify that the suite daemon stopped")


def forget_containers(labelled, run=docker):
    listing = ("ps", "-aq", "--filter", labelled)
    if containers := run(*listing).split():
        run("rm", "-f", *containers)
        if run(*listing).split():
            raise RuntimeError("the suite still has containers after removal")


def forget_install(install_id, run):
    labelled = f"label=hostbox.install={install_id}"
    forget_containers(labelled, run=run)
    for kind in ("volume", "network"):
        if found := run(kind, "ls", "-q", "--filter", labelled).split():
            run(kind, "rm", *found)


def forget_volumes(names, run=docker):
    """Only the volumes the suite saw its own machine mount, by id, and no other."""
    for name in names:
        if run("volume", "ls", "-q", "--filter", f"name=^{name}$").split():
            run("volume", "rm", name)


def _mounted(mountinfo):
    rows = (line.split(" - ")[0].split() for line in mountinfo.splitlines())
    return any(len(row) > 4 and row[4] == NETNS_FOLDER for row in rows)


def netns_found(folder=NETNS, mountinfo=MOUNTINFO):
    """Whether /run/netns was a folder, and a mount, before `ip netns add`, which
    makes both when they are missing and whose delete leaves them."""
    return folder.is_dir(), _mounted(mountinfo.read_text())


def forget_netns(found, folder=NETNS, mountinfo=MOUNTINFO, run=subprocess.run):
    """The bind `ip netns add` made of the folder on itself goes, and the folder if
    it made that too, once no namespace is named there. A mount that was there, a
    name another tool added since, or a mount of another shape stays."""
    was_folder, was_mounted = found
    if was_mounted or not folder.is_dir() or any(folder.iterdir()):
        return
    if self_bound(mounts := mountinfo.read_text()):
        run(["umount", NETNS_FOLDER], check=True)
        mounts = mountinfo.read_text()
    if not was_folder and not _mounted(mounts):
        folder.rmdir()


def make_claims(claims=None) -> bool:
    """The folder of the host's uid claims, where nothing made it. An installed
    hostboxd's, or a contributor's, was there, so it is not the suite's."""
    claims = claims or uid_claims.CLAIMS
    try:
        claims.parent.mkdir()
    except OSError:  # it is there, or this is not root, and the runs claim nothing
        return False
    return True


def forget_claims(claims=None):
    """No lock joins uid writers to cleanup. Only empty directories may go."""
    claims = claims or uid_claims.CLAIMS
    for folder in (claims, claims.parent):
        if claims.parent.is_symlink():
            break
        try:
            folder.rmdir()
        except FileNotFoundError:
            continue
        except OSError as why:
            if why.errno not in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                raise
            if folder == claims.parent:
                return
            break
    else:
        return
    message = f"leaving unverified uid claims in {claims}"
    warnings.warn(message, RuntimeWarning, stacklevel=2)


def pause_service(manage):
    """Restart only a service we saw active and verified we stopped."""
    state = manage("state")
    if state == "inactive":
        return None
    if state != "active":
        raise RuntimeError("cannot verify the installed service state")
    manage("stop")
    if manage("state") != "inactive":
        raise RuntimeError("cannot verify that the installed service stopped")

    def restart():
        if manage("state") != "inactive":
            raise RuntimeError("installed service state changed during cleanup")
        manage("start")

    return restart


def recover(cleanups, restore, restart=None, *, original=None):
    """Try every cleanup and full restoration. Never restart into uncertain state."""
    errors = []
    for action in [*cleanups, restore]:
        try:
            action()
        except BaseException as error:
            errors.append(error)
    if restart and not errors:
        try:
            restart()
        except BaseException as error:
            errors.append(error)
    if errors:
        if original is not None:
            errors.insert(0, original)
        raise BaseExceptionGroup("isolation teardown failed", errors)
