from itertools import count
from unittest.mock import Mock

import pytest
import tidy
from tidy import forget_netns, forget_template, netns_found

NAME, TAG = "isolation-1", "hostbox-template-isolation-1"


class Engine:
    """A Docker engine beside an installed hostboxd, whose pass runs after every
    command: it holds each tagged template, and drops a holder of an untagged one."""

    def __init__(self):
        self.tags, self.images, self.holders = {TAG: "sha256:1"}, {"sha256:1"}, {}
        self.ids = count()
        self.hostboxd()

    def hostboxd(self):
        if TAG in self.tags and not self.holders:
            self.holders[f"hold{next(self.ids)}"] = self.tags[TAG]
        if TAG not in self.tags:
            self.holders.clear()

    def __call__(self, *argv):
        said = self.said(*argv)
        self.hostboxd()
        return said

    def said(self, *argv):
        if argv[:2] == ("image", "inspect"):
            found = self.tags.get(argv[-1], argv[-1])
            return found + "\n" if found in self.images else ""
        if argv[:2] == ("ps", "-aq"):
            return "".join(f"{holder}\n" for holder in self.holders)
        if argv[0] == "rm":
            for holder in argv[2:]:
                self.holders.pop(holder, None)
            return ""
        if argv[0] == "rmi":
            what = argv[-1]
            image = self.tags.get(what, what)
            if image in self.holders.values() and "-f" not in argv:
                return ""
            self.tags.pop(what, None)
            if image not in self.holders.values() and image not in self.tags.values():
                self.images.discard(image)
            return f"Deleted: {image}\n"
        raise AssertionError(f"unexpected docker {argv}")


def test_a_plain_rmi_beside_an_install_leaves_the_image():
    engine = Engine()
    engine("rmi", TAG)
    assert engine.images and engine.holders


def test_forgetting_a_template_beside_an_install_leaves_nothing():
    engine = Engine()
    forget_template(NAME, TAG, run=engine, seconds=1, tick=0)
    assert (engine.tags, engine.images, engine.holders) == ({}, set(), {})


def test_an_engine_that_does_not_answer_is_not_an_empty_engine():
    def down(argv, **_):
        return Mock(returncode=1, stdout="", stderr="Cannot connect to Docker")

    with pytest.raises(RuntimeError, match="Cannot connect"):
        forget_template(NAME, TAG, run=lambda *argv: tidy.docker(*argv, run=down))
    gone = Mock(returncode=1, stdout="", stderr="Error: No such image: x")
    assert tidy.docker("image", "inspect", "x", run=lambda *a, **k: gone) == ""


RUN = "26 25 0:23 / /run rw,nosuid,nodev shared:5 - tmpfs tmpfs rw,mode=755\n"
BOUND = "612 26 0:23 /netns /run/netns rw,nosuid,nodev shared:350 - tmpfs tmpfs rw\n"
OWN_TMPFS = "612 26 0:61 / /run/netns rw shared:350 - tmpfs tmpfs rw\n"


def netns_host(tmp_path, mounts, folder=True, names=()):
    """A host's /run/netns and mount table, and the umounts asked of it."""
    (tmp_path / "mountinfo").write_text(mounts)
    netns = tmp_path / "run/netns"
    if folder:
        netns.mkdir(parents=True)
    for name in names:
        (netns / name).touch()
    calls = []

    def umount(argv, check):
        calls.append(argv)
        (tmp_path / "mountinfo").write_text(RUN)

    return netns, tmp_path / "mountinfo", umount, calls


def test_the_suite_unmounts_the_netns_bind_it_made_and_the_folder_it_made(tmp_path):
    netns, info, umount, calls = netns_host(tmp_path, RUN, folder=False)
    found = netns_found(netns, info)
    netns.mkdir(parents=True)
    info.write_text(RUN + BOUND)
    forget_netns(found, netns, info, run=umount)
    assert calls == [["umount", "/run/netns"]] and not netns.exists()


def test_the_suite_unmounts_its_bind_of_a_folder_that_was_there_and_keeps_it(tmp_path):
    netns, info, umount, calls = netns_host(tmp_path, RUN)
    found = netns_found(netns, info)
    info.write_text(RUN + BOUND)
    forget_netns(found, netns, info, run=umount)
    assert calls == [["umount", "/run/netns"]] and netns.is_dir()


@pytest.mark.parametrize(
    ("before", "after", "names"),
    [
        (RUN + BOUND, RUN + BOUND, ()),
        (RUN, RUN + BOUND, ("another",)),
        (RUN, RUN + OWN_TMPFS, ()),
    ],
    ids=["mounted-before", "a-namespace-named-since", "another-tools-mount"],
)
def test_the_suite_leaves_a_netns_mount_it_cannot_call_its_own(
    tmp_path, before, after, names
):
    netns, info, umount, calls = netns_host(tmp_path, before)
    found = netns_found(netns, info)
    info.write_text(after)
    for name in names:
        (netns / name).touch()
    forget_netns(found, netns, info, run=umount)
    assert calls == [] and netns.is_dir()
