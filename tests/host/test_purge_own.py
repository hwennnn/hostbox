import contextlib
import fcntl
import json
import os
import socket

import pytest
from install_fakes import FACTS, Machine, release_at

from hostbox.host import builds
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
        self.ids, self.used = set(self.tags.values()), set()

    def find(self, ref):
        if ref in self.ids:
            return ref
        if ref in self.tags:
            return self.tags[ref]
        raise Failed(f"no such image: {ref}")

    def untag(self, ref):
        if self.find(ref) in self.used:
            raise Failed(f"conflict: unable to remove {ref}: a container uses it")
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
            self.untag(argv[-1])
        elif argv[2] == "inspect" and argv[-2] == builds.COUNT:
            image = self.find(argv[-1])
            return str(sum(i == image for i in self.tags.values()))
        elif argv[2] == "inspect" and argv[-2] == "{{json .RepoTags}}":
            image = self.find(argv[-1])
            return json.dumps(sorted(t for t, i in self.tags.items() if i == image))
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


def test_purge_says_the_image_that_was_there_before_is_gone(machine, release, capsys):
    engine, box = holding(machine, {f"{REPO}:latest": "dddddddddddd"})
    host.install(box, release, FACTS)
    engine.ids.discard("dddddddddddd")
    purge(box)
    assert engine.tags == {} and engine.ids == set()
    said = f"{REPO}:latest named dddddddddddd before the install, which is gone"
    assert said in capsys.readouterr().out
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


def test_purge_removes_what_a_dead_build_recorded_and_nothing_else(machine, release):
    image, candidate = "cccccccccccc", "hostbox-candidate-dev:"
    planted = [candidate + "f" * 32, f"{REPO}:mine", candidate + "2" * 32]
    kept = dict.fromkeys(planted, image)
    engine, box = holding(machine, kept | {candidate + "1" * 32: image})
    host.install(box, release, FACTS)
    (made := machine.root / "var/lib/hostbox/builds").mkdir()
    for run in ("1" * 32, "2" * 32):
        names = {"tags": [candidate + run], "containers": [f"hostbox-check-{run}"]}
        (made / f"{run}.json").write_text(json.dumps(names))
    (made / "prod.json").write_text(
        json.dumps({"tags": ["customer-api:prod"], "containers": ["customer-prod"]})
    )
    other = {"tags": [f"customer-api:{'3' * 32}"], "containers": [f"db-{'3' * 32}"]}
    (made / f"{'3' * 32}.json").write_text(json.dumps(other))
    with (made / f"{'2' * 32}.json").open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # a build that still runs
        with pytest.raises(Refused, match="template build is running"):
            purge(box)
        assert all((made / f"{run * 32}.json").exists() for run in "12")
        assert not [argv for argv in engine.calls if argv[1:3] == ("rm", "-f")]
    purge(box)
    assert engine.tags == dict.fromkeys(planted[:2], image)
    removed = [argv[-1] for argv in engine.calls if argv[1:3] == ("rm", "-f")]
    assert sorted(removed) == [f"hostbox-check-{run * 32}" for run in "12"]


def test_two_builds_at_once_both_keep_their_tags_for_a_purge(tmp_path):
    import threading

    reads = threading.Barrier(2, timeout=2)

    def slow(tag):
        with contextlib.suppress(threading.BrokenBarrierError):
            reads.wait()
        return ""

    def one(name):
        builds.note(tmp_path, [f"hostbox-template-{name}:latest"], "sha256:a", slow)

    threads = [threading.Thread(target=one, args=(name,)) for name in ("dev", "shop")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(json.loads((tmp_path / "built.json").read_text())) == 2


def test_purge_removes_or_puts_back_the_tags_an_installs_build_gave(machine, release):
    dev, shop, mine = "hostbox-template-dev", "hostbox-template-shop", "dddddddddddd"
    before = {f"{dev}:mine": mine, f"{dev}:latest": mine}
    engine, box = holding(machine, before)
    host.install(box, release, FACTS)
    data, made = machine.root / "var/lib/hostbox", "ffffffffffff"
    for tags in ([f"{dev}:latest", f"{dev}:{made}"], [f"{shop}:latest"]):
        builds.note(data, tags, made, lambda tag: engine.tags.get(tag, ""))
        engine.ids.add(made)
        engine.tags |= dict.fromkeys(tags, made)
    engine.tags[f"{shop}:latest"] = mine  # the owner's since
    purge(box)
    assert engine.tags == before | {f"{shop}:latest": mine}
    assert made not in engine.ids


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


@pytest.mark.parametrize("kept", [[], ["ex_01jc0000000000000000000000"]])
def test_purge_removes_the_exec_ids_docker_keeps(box, machine, release, kept):
    host.install(box, release, FACTS)
    run = run_files(machine.root)
    (run / "execs").mkdir(mode=0o700)
    for token in kept:
        (run / "execs" / token).write_text("dd2741316be63b22" * 4)
    purge(box)
    assert not os.path.lexists(run)


@pytest.mark.parametrize(
    "name",
    ["execs/link", "execs/folder/valuable", "execs/notes", "execs/linked",
     "execs/open"],
)  # fmt: skip
def test_purge_refuses_in_execs_what_is_no_kept_id(box, machine, release, name):
    host.install(box, release, FACTS)
    run = run_files(machine.root)
    (run / name).parent.mkdir(parents=True)
    if name.endswith("link"):
        os.symlink("/etc/shadow", run / name)
    elif name.endswith("linked"):  # another name for a file that is someone's
        (run / "elsewhere").write_text("dd2741316be63b22" * 4)
        os.link(run / "elsewhere", run / name)
        (run / "elsewhere").rename(machine.root / "elsewhere")
    elif name.endswith("open"):  # a folder anyone can put a file in
        (run / name).write_text("dd2741316be63b22" * 4)
        (run / "execs").chmod(0o777)
    else:
        (run / name).write_text("not hostbox's")
    with pytest.raises(Refused, match="run/hostbox"):
        purge(box)
    assert os.path.lexists(run / name)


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


EGRESS = "hostbox-egress:0123456789ab"


@pytest.mark.parametrize("held", [False, True])
def test_purge_removes_the_proxy_image_hostboxd_built_and_nothing_else(
    machine, release, held
):
    """The tag while it names what the build gave it, then each step by id without
    its parents; an image there before stays, and so does one a container keeps,
    though its steps go, as on the containerd image store."""
    theirs = {"hostbox-egress:fedcba987654": "eeeeeeeeeeee", REPO + ":mine": "dddd"}
    engine, box = holding(machine, theirs)
    host.install(box, release, FACTS)
    data, steps = machine.root / "var/lib/hostbox", ["s1s1s1s1s1s1", "s2s2s2s2s2s2"]
    builds.proxy_image(data, EGRESS, sorted(engine.ids))
    engine.ids |= {*steps, "pppppppppppp"}
    engine.tags[EGRESS] = "pppppppppppp"
    if held:
        engine.used.add("pppppppppppp")
    builds.proxy_image(data, EGRESS, None, ["pppppppppppp", *reversed(steps)])
    purge(box)
    left = {"pppppppppppp"} if held else set()
    assert engine.ids == set(theirs.values()) | left
    assert engine.tags == theirs | ({EGRESS: "pppppppppppp"} if held else {})
    assert ("docker", "rmi", "--no-prune", EGRESS) in engine.calls
