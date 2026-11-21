import contextlib
import os
import socket

import pytest
from install_fakes import FACTS, Machine, release_at

from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.plan import Refused

REPO = "hostbox-template-base"


class Engine(Machine):
    """Docker's tags and images: a load tags `latest`, and an image goes with its
    last tag, as on the containerd image store."""

    def __init__(self, root, tags):
        super().__init__(root)
        self.tags, self.archive = dict(tags), "aaaaaaaaaaaa"
        self.ids = set(self.tags.values())

    def find(self, ref):
        if ref in self.ids:
            return ref
        if ref in self.tags:
            return self.tags[ref]
        raise Failed(f"no such image: {ref}")

    def untag(self, ref):
        if ref in self.tags:
            image = self.tags.pop(ref)
            if image not in self.tags.values():
                self.ids.discard(image)
            return
        if sum(image == self.find(ref) for image in self.tags.values()) > 1:
            raise Failed(f"conflict: {ref} is referenced in multiple repositories")
        self.tags = {tag: image for tag, image in self.tags.items() if image != ref}
        self.ids.discard(ref)

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[0] != "docker" or argv[1] not in ("load", "tag", "rmi", "image"):
            return super().__call__(argv)
        self.calls.append(argv)
        if argv[1] == "load":
            self.ids.add(self.archive)
            self.tags[f"{REPO}:latest"] = self.archive
        elif argv[1] == "tag":
            self.tags[argv[3]] = self.find(argv[2])
        elif argv[1] == "rmi":
            self.untag(argv[2])
        elif argv[2] == "inspect":
            return self.find(argv[-1])
        elif argv[2] == "ls":
            found = (tag.split(":") + [image] for tag, image in self.tags.items())
            return "".join(f"{t} {i}\n" for r, t, i in found if r == argv[-1])
        return ""


def holding(machine, tags):
    engine = Engine(machine.root, tags)
    return engine, Box(root=engine.root, run=engine, ready=lambda: None, gid=engine.gid)


def purge(box):
    host.uninstall(box, lambda: None, "host", True, "host")


def test_purge_puts_back_a_latest_tag_that_was_there_before(machine, release):
    engine, box = holding(machine, {f"{REPO}:latest": "dddddddddddd"})
    host.install(box, release, FACTS)
    assert engine.tags[f"{REPO}:latest"] == "aaaaaaaaaaaa"
    purge(box)
    assert engine.tags == {f"{REPO}:latest": "dddddddddddd"}
    assert engine.ids == {"dddddddddddd"}


def test_purge_keeps_an_image_that_was_there_before_through_an_upgrade(
    machine, release, tmp_path
):
    tags = {f"{REPO}:latest": "aaaaaaaaaaaa", "shop:1": "eeeeeeeeeeee"}
    engine, box = holding(machine, tags)
    host.install(box, release, FACTS)
    engine.archive = "bbbbbbbbbbbb"
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS)
    assert engine.tags[f"{REPO}:latest"] == "bbbbbbbbbbbb"
    purge(box)
    assert engine.tags == tags
    assert engine.ids == {"aaaaaaaaaaaa", "eeeeeeeeeeee"}


def test_purge_goes_on_when_the_image_that_was_there_before_is_gone(machine, release):
    engine, box = holding(machine, {f"{REPO}:latest": "dddddddddddd"})
    host.install(box, release, FACTS)
    engine.ids.discard("dddddddddddd")
    purge(box)
    assert engine.tags == {} and engine.ids == set()
    assert not (engine.root / "var/lib/hostbox").exists()


def test_purge_removes_the_tags_it_gave_an_image_that_was_there_before(
    machine, release
):
    engine, box = holding(machine, {"shop:1": "aaaaaaaaaaaa"})
    host.install(box, release, FACTS)
    purge(box)
    assert engine.tags == {"shop:1": "aaaaaaaaaaaa"}
    assert engine.ids == {"aaaaaaaaaaaa"}


def test_purge_keeps_a_tag_the_owner_gave_the_image_after_the_install(machine, release):
    engine, box = holding(machine, {"shop:1": "aaaaaaaaaaaa"})
    host.install(box, release, FACTS)
    engine.tags[f"{REPO}:owner-backup"] = "aaaaaaaaaaaa"
    purge(box)
    assert engine.tags == {
        "shop:1": "aaaaaaaaaaaa",
        f"{REPO}:owner-backup": "aaaaaaaaaaaa",
    }


@pytest.mark.parametrize("again", [True, False])
@pytest.mark.parametrize("step", ["load", "tag"])
def test_an_install_killed_after_its_load_still_owns_the_image(
    machine, release, step, again
):
    engine = Engine(machine.root, {})

    def killed(argv):
        said = engine(argv)
        if tuple(argv[:2]) == ("docker", step) and not killed.done:
            killed.done = True
            raise Failed("killed")
        return said

    killed.done = False
    box = Box(root=engine.root, run=killed, ready=lambda: None, gid=engine.gid)
    with pytest.raises(Failed, match="killed"):
        host.install(box, release, FACTS)
    if again:
        host.install(box, release, FACTS)
    purge(box)
    assert engine.tags == {} and engine.ids == set()


def run_files(root):
    run = root / "run/hostbox"
    (run / "uids").mkdir(parents=True, mode=0o700)
    for name in ("hostboxd.pid", "hostboxd.url", "hostboxd.log"):
        (run / name).write_text("4242\n")
    os.symlink("0123456789abcdef", run / "uids/201000")
    # The Firecracker runtime's control socket, bound by a relative name to stay
    # under the length limit of a socket's path.
    with contextlib.chdir(run), socket.socket(socket.AF_UNIX) as control:
        control.bind("egress-0123.sock")
    return run


def test_purge_removes_the_run_files(box, machine, release):
    host.install(box, release, FACTS)
    run = run_files(machine.root)
    purge(box)
    assert not run.exists() and not os.path.lexists(run)


@pytest.mark.parametrize(
    "name", ["other", "egress-owner.sock/valuable", "hostboxd.pid/valuable"]
)
def test_purge_refuses_a_run_file_hostbox_did_not_make(box, machine, release, name):
    host.install(box, release, FACTS)
    run = run_files(machine.root)
    if "/" in name:
        (run / name).parent.unlink(missing_ok=True)
        (run / name).parent.mkdir()
    (run / name).write_text("not hostbox's")
    with pytest.raises(Refused, match="run/hostbox"):
        purge(box)
    assert (run / name).read_text() == "not hostbox's"
    assert (machine.root / "var/lib/hostbox/hostbox.sqlite3").exists()
