from itertools import count
from unittest.mock import Mock

import pytest
import tidy
from tidy import (
    forget_claims,
    forget_netns,
    forget_template,
    make_claims,
    netns_found,
)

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


def test_the_empty_claims_folder_the_suite_made_goes(tmp_path):
    claims = tmp_path / "hostbox/uids"
    assert make_claims(claims)
    claims.mkdir()
    forget_claims(claims)
    assert not claims.parent.exists()


def test_a_claims_folder_that_was_there_is_not_the_suites(tmp_path):
    claims = tmp_path / "hostbox/uids"
    claims.mkdir(parents=True)
    assert not make_claims(claims)


def test_what_the_suite_did_not_put_beside_its_claims_stays(tmp_path):
    claims = tmp_path / "hostbox/uids"
    assert make_claims(claims)
    (claims.parent / "hostboxd.pid").write_text("7")
    forget_claims(claims)
    assert (claims.parent / "hostboxd.pid").read_text() == "7"


def test_concurrent_claims_stay(tmp_path):
    claims = tmp_path / "hostbox/uids"
    assert make_claims(claims)
    claims.mkdir()
    for uid, owner in enumerate(("ours", "ours/egress", "foreign", "ours-extra")):
        (claims / str(uid)).symlink_to(owner)
    with pytest.warns(RuntimeWarning, match="claims"):
        forget_claims(claims)
    kept = sorted(str(link.readlink()) for link in claims.iterdir())
    assert kept == ["foreign", "ours", "ours-extra", "ours/egress"]


def test_replacement_claim_survives_cleanup(tmp_path, monkeypatch):
    from pathlib import Path

    claims = tmp_path / "hostbox/uids"
    assert make_claims(claims)
    claims.mkdir()
    link = claims / "201000"
    link.symlink_to("ours")
    remove = Path.rmdir

    def substituted(folder):
        if folder == claims:
            link.unlink()
            link.symlink_to("foreign")
        return remove(folder)

    monkeypatch.setattr(Path, "rmdir", substituted)
    with pytest.warns(RuntimeWarning, match="claims"):
        forget_claims(claims)
    assert str(link.readlink()) == "foreign"


@pytest.mark.parametrize("failure", ["shutdown", "removal", "still listed"])
def test_uncertain_shutdown_or_removal_preserves_claims(tmp_path, failure):
    claims = tmp_path / "hostbox/uids"
    assert make_claims(claims)
    claims.mkdir()
    link = claims / "201000"
    link.symlink_to("ours")
    rig = Mock(home=tmp_path, runtime="docker")
    rig.process.poll.return_value = None if failure == "shutdown" else 0

    def engine(*argv):
        if argv[0] == "ps":
            return "container"
        if argv[0] == "rm":
            if failure == "removal":
                refused = Mock(returncode=1, stdout="", stderr="busy")
                return tidy.docker(*argv, run=lambda *a, **k: refused)
            return ""
        pytest.fail(f"unexpected cleanup: {argv}")

    fake = Mock(side_effect=engine)
    with pytest.raises(RuntimeError, match="cannot verify|busy|still has containers"):
        tidy.stop_rig(rig)
        tidy.forget_containers("fixture", run=fake)
    if failure == "shutdown":
        fake.assert_not_called()
    with pytest.warns(RuntimeWarning, match="claims"):
        forget_claims(claims)
    assert str(link.readlink()) == "ours"


@pytest.mark.parametrize("failure", ["stop", "remove", "relist", "volumes", "networks"])
@pytest.mark.parametrize("restore_fails", [False, True])
def test_recovery_keeps_every_error_and_finishes_other_rigs(failure, restore_fails):
    events = []
    first = RuntimeError(failure)
    second = RuntimeError("firewall")

    def restore():
        events.append("restore")
        if restore_fails:
            raise second

    listing = iter(["list", "relist"])

    def engine(*args):
        if args[0] == "ps":
            step = next(listing)
        elif args[0] == "rm":
            step = "remove"
        else:
            step = args[0] + "s" if args[1] == "rm" else "list"
        if step == failure:
            events.append(step)
            raise first
        return "" if step == "relist" else "fixture"

    def broken():
        rig = Mock()
        if failure == "stop":
            events.append("stop")
            rig.stop.side_effect = first
        tidy.stop_rig(rig)
        tidy.forget_install("ours", engine)

    with pytest.raises(BaseExceptionGroup) as caught:
        tidy.recover([broken, lambda: events.append("other")], restore,
                     lambda: events.append("start"))
    assert events == [failure, "other", "restore"]
    assert caught.value.exceptions == ((first, second) if restore_fails else (first,))


@pytest.mark.parametrize("state", ["active", "inactive", "unknown"])
def test_recovery_only_restarts_the_service_it_stopped(state):
    events = []

    def manage(action):
        events.append(action)
        return state if len(events) == 1 else "inactive"

    if state == "unknown":
        with pytest.raises(RuntimeError):
            tidy.pause_service(manage)
        assert events == ["state"]
        return
    restart = tidy.pause_service(manage)
    tidy.recover([lambda: events.append("clean")], lambda: events.append("restore"),
                 restart)
    if state == "active":
        assert events == [
            "state", "stop", "state", "clean", "restore", "state", "start"
        ]
    else:
        assert events == ["state", "clean", "restore"]


@pytest.mark.parametrize("failure", ["restore", "restart"])
def test_recovery_reports_failed_restoration_or_restart(failure):
    restore, restart = Mock(), Mock()
    broken = restore if failure == "restore" else restart
    broken.side_effect = RuntimeError(failure)
    with pytest.raises(BaseExceptionGroup) as caught:
        tidy.recover([], restore, restart)
    assert caught.value.exceptions == (broken.side_effect,)
    assert restart.call_count == int(failure == "restart")


@pytest.mark.parametrize("states", [
    ["active", "ok", "active"], ["active", "ok", "inactive", "activating"],
    ["active", RuntimeError("stop refused")],
])  # fmt: skip
def test_unverified_transition_never_starts_service(states):
    manage = Mock(side_effect=states)
    with pytest.raises(RuntimeError):
        restart = tidy.pause_service(manage)
        restart()
    assert all(call.args != ("start",) for call in manage.call_args_list)


def test_setup_and_restoration_errors_survive_together():
    setup = RuntimeError("startup")
    restore = RuntimeError("restore")
    with pytest.raises(BaseExceptionGroup) as caught:
        tidy.recover([], Mock(side_effect=restore), original=setup)
    assert caught.value.exceptions == (setup, restore)


def test_docker_timeout_still_restores_firewall():
    timeout = tidy.subprocess.TimeoutExpired(["docker"], 30)
    run, restore, restart = Mock(side_effect=timeout), Mock(), Mock()
    with pytest.raises(BaseExceptionGroup) as caught:
        tidy.recover([lambda: tidy.docker("ps", run=run)], restore, restart)
    assert caught.value.exceptions == (timeout,)
    restore.assert_called_once_with()
    restart.assert_not_called()
    assert 0 < run.call_args.kwargs["timeout"] <= 60
