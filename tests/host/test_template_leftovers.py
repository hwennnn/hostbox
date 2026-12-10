"""A purge names each image with hostbox's label that it leaves, and a rollback what
the builds since the upgrade made, which a purge by the older release may not read."""

import json
import sys
from pathlib import Path

import pytest
from install_fakes import FACTS, PROXY, release_at, vm_release_at
from test_purge_own import DEBIAN, EGRESS, Engine, build_proxy_pulling, holding, purge

from hostbox.egress import docker as egress
from hostbox.host import boot, builds
from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.install import Options

DEV = "hostbox-template-dev"
OLD, STEP1, STEP2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64, "sha256:" + "3" * 64
SHOP, USED, NEW = "sha256:" + "4" * 64, "sha256:" + "5" * 64, "sha256:" + "6" * 64


class Labelled(Engine):
    """Images by full id, each with hostbox's label, and the containers on them."""

    def __init__(self, root, tags, labelled, containers=()):
        super().__init__(root, tags)
        self.ids |= set(labelled)
        self.labelled, self.using = list(labelled), dict(containers)

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        said = " ".join(argv)
        if said.startswith("docker image ls -a --no-trunc --filter label=hostbox.t"):
            self.calls.append(argv)
            rows = []
            for image in (x for x in self.labelled if x in self.ids):
                tags = [t for t, i in self.tags.items() if i == image]
                rows += [f"{image} {tag}" for tag in tags or ["<none>:<none>"]]
            return "\n".join(rows) + "\n"
        if said.startswith("docker ps -a --format"):
            return "".join(f"{name} {image}\n" for name, image in self.using.items())
        if said.startswith("docker image inspect --format {{len .RepoTags}}"):
            return str(sum(i == self.find(argv[-1]) for i in self.tags.values()))
        if argv[1:3] == ("rmi", "--no-prune") and argv[-1] in self.tags:
            return super().__call__(argv)  # a tag goes, and its image with its last
        if argv[1:3] == ("rmi", "--no-prune"):
            if argv[-1] in self.tags.values():
                raise Failed("conflict: image has a tag")
            self.calls.append(argv)
            self.ids.discard(argv[-1])
            return ""
        return super().__call__(argv)


def engine_box(machine, labelled, tags=None, containers=()):
    engine = Labelled(machine.root, tags or {}, labelled, containers)
    return engine, Box(root=engine.root, run=engine, ready=lambda: None, gid=engine.gid)


def made_since(engine, labelled, tags=None, containers=()):
    """Images with hostbox's label that come to the engine after the install."""
    engine.labelled[:0] = labelled  # the newest first, as the engine lists them
    engine.ids |= set(labelled)
    engine.tags |= tags or {}
    engine.using |= dict(containers)


def test_a_purge_names_each_labelled_image_it_leaves_and_the_command(
    machine, release, capsys
):
    tags = {f"{DEV}:latest": OLD, f"{DEV}:111111111111": OLD, "shop:prod": SHOP,
            f"{DEV}:555555555555": USED}  # fmt: skip
    engine, box = engine_box(machine, [])
    host.install(box, release, FACTS)
    made_since(engine, [OLD, STEP1, STEP2, SHOP, USED], tags, {"web": USED[7:19]})
    purge(box)
    assert {OLD, STEP1, STEP2, SHOP, USED} <= engine.ids  # none of them recorded
    out = capsys.readouterr().out
    unrecorded = "made since this install began, and no record says it made it"
    assert f"{OLD[7:19]} {DEV}:latest {DEV}:111111111111: {unrecorded}." in out
    assert f"{STEP1[7:19]} untagged: {unrecorded}." in out
    assert f"{SHOP[7:19]} shop:prod: it carries the tag shop:prod." in out
    assert f"{USED[7:19]} {DEV}:555555555555: the container web uses it." in out
    rmi = f"docker rmi {DEV}:latest {DEV}:111111111111 {STEP1} {STEP2}"
    assert f"another checkout's or install's: {rmi}" in out


CHECKOUT = [f"sha256:{n:064x}" for n in range(0x70, 0x7C)]  # 12 untagged


def test_what_was_on_the_engine_before_the_install_stays_out_of_the_line(
    machine, release, capsys
):
    tags = {f"{DEV}:latest": OLD, "hostbox-template-base:ffffffffffff": SHOP}
    engine, box = engine_box(machine, [OLD, SHOP, *CHECKOUT], tags)
    host.install(box, release, FACTS)
    data = machine.root / "var/lib/hostbox"
    recorded = json.loads((data / "labelled.json").read_text())["images"]
    assert set(recorded) == {OLD, SHOP, *CHECKOUT}
    made_since(engine, [STEP1, NEW])
    host.install(box, release, FACTS)  # a rerun keeps the first run's record
    assert json.loads((data / "labelled.json").read_text())["images"] == recorded
    purge(box)
    out = capsys.readouterr().out
    before = "it was on the engine before this install"
    assert f"{OLD[7:19]} {DEV}:latest: {before}." in out
    assert f"{SHOP[7:19]} hostbox-template-base:ffffffffffff: {before}." in out
    assert f"  12 untagged images: {before}." in out
    assert CHECKOUT[0][7:19] not in out  # counted, not listed one per line
    assert out.count("untagged: made since") == 2
    rmi = f"docker rmi {STEP1} {NEW}\n"
    assert f"another checkout's or install's: {rmi}" in out


def test_an_install_from_a_release_that_recorded_none_offers_no_removal(
    machine, release, tmp_path, capsys
):
    engine, box = engine_box(machine, [OLD, STEP1], {f"{DEV}:latest": OLD})
    host.install(box, release, FACTS)
    data = machine.root / "var/lib/hostbox"
    (data / "labelled.json").unlink()  # as a release from before the record left it
    engine.archive = "bbbbbbbbbbbb"
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), FACTS)
    assert not (data / "labelled.json").exists()  # an upgrade never guesses
    made_since(engine, [NEW])
    purge(box)
    out = capsys.readouterr().out
    unknown = "no record says whether it was on the engine before this install"
    assert f"{OLD[7:19]} {DEV}:latest: {unknown}." in out
    assert f"{NEW[7:19]} untagged: {unknown}." in out
    assert "docker rmi" not in out
    assert "docker image inspect -f '{{.Created}}' <id>" in out


def test_a_purge_that_leaves_no_labelled_image_says_nothing_of_them(
    machine, release, capsys
):
    engine, box = engine_box(machine, [])
    host.install(box, release, FACTS)
    purge(box)
    assert "docker rmi" not in capsys.readouterr().out


def test_a_rollback_removes_the_step_images_and_names_the_versions_built_since(
    machine, release, tmp_path, capsys, monkeypatch
):
    engine, box = engine_box(machine, [NEW, STEP1, STEP2])
    host.install(box, release, FACTS)
    engine.archive = "bbbbbbbbbbbb"
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), FACTS)
    monkeypatch.setattr(builds, "running", lambda: "0.2.0")
    data = machine.root / "var/lib/hostbox"
    for image in (STEP1, STEP2, NEW):
        builds.made(data, image)
    built = [f"{DEV}:latest", f"{DEV}:{NEW[7:19]}"]
    builds.note(data, built, NEW, lambda tag: "")
    engine.tags |= dict.fromkeys(built, NEW)
    capsys.readouterr()
    assert host.rollback(box) == "0.1.0"
    removed = [argv[-1] for argv in engine.calls if argv[1:3] == ("rmi", "--no-prune")]
    assert removed == [STEP1, STEP2] and NEW in engine.ids
    assert engine.tags[f"{DEV}:latest"] == NEW
    out = capsys.readouterr().out
    assert f"Built by 0.2.0, and kept: template dev {NEW[7:19]}" in out
    assert "a purge by 0.1.0 may leave it" in out
    assert f"once nothing uses it: docker rmi {' '.join(built)}" in out
    loaded = json.loads((data / "built.json").read_text())[PROXY]["gave"]  # by 0.1.0
    assert json.loads((data / "images.json").read_text())["images"] == [loaded, NEW]


EGRESS_B, PROXY_B = "hostbox-egress:bbbbbbbbbbbb", "sha256:" + "b" * 64
LATE, NEWER = "sha256:" + "a" * 64, ("0.2.0", "bbbbbbbbbbbb")


def build(engine, data, tag=EGRESS_B, chain=(PROXY_B,), rooted=True):
    builds.proxy_image(data, tag, sorted(engine.ids))
    engine.ids |= set(chain)
    engine.tags[tag] = chain[0]
    builds.proxy_image(data, tag, None, list(chain), rooted)


def roll_back_past_a_proxy_build(machine, release, tmp_path, monkeypatch, using=(),
                                 spoil=None, base=DEBIAN, late=False):  # fmt: skip
    """The older release builds its proxy, pulling the base, and one more if `late`,
    as the upgrade stops it; the newer one on that base; then a rollback."""
    engine, box = build_proxy_pulling(machine, release, {}, using)
    engine.archive, data = "bbbbbbbbbbbb", machine.root / "var/lib/hostbox"
    stop = host.stop_hostboxd
    if late:  # as the code of the older release, which runs it again on the image
        monkeypatch.setattr(host, "stop_hostboxd", lambda box: (
            build(engine, data, EGRESS, [LATE]), engine.used.add(LATE), stop(box)))
    monkeypatch.setattr(builds, "running", lambda: "0.1.0")
    host.upgrade(box, release_at(tmp_path / "newer", *NEWER), FACTS)
    monkeypatch.setattr(builds, "running", lambda: "0.2.0")
    engine.tags[f"debian@{base}"] = base
    build(engine, data, EGRESS_B, [PROXY_B, STEP1, base])
    spoil(data) if spoil else None
    engine.calls.clear()
    assert host.rollback(box) == "0.1.0"
    return engine


@pytest.mark.parametrize("using, late", [({}, False), ({}, True),
                                         ({"egress": "pppppppppppp", "e": DEBIAN}, 0)])
def test_a_rollback_names_only_what_the_newer_release_built(
    machine, release, tmp_path, capsys, monkeypatch, using, late
):
    roll_back_past_a_proxy_build(machine, release, tmp_path, monkeypatch, using,
                                 late=late)  # fmt: skip
    out = capsys.readouterr().out
    assert f"Built by 0.2.0, and kept: image {PROXY_B[7:19]}" in out
    assert f"once nothing uses it: docker rmi {EGRESS_B}\n" in out
    assert out.count("Built by") == 1 and "Pulled" not in out
    for older in ("ppppp", EGRESS, DEBIAN[7:19], "debian:", LATE[7:19]):
        assert older not in out


@pytest.mark.parametrize("fail", [None, *range(28)])
def test_a_rollback_names_a_pulled_base_and_no_removal_unless_the_engine_answers(
    machine, release, tmp_path, capsys, monkeypatch, fail
):
    calls, report = [], builds.kept_since

    def run(docker, *argv):  # the Nth call the report makes to the engine fails
        if len(calls) == fail:
            raise Failed(f"docker {argv[0]} failed: error during connect")
        return calls.append(argv) or docker(*argv)
    monkeypatch.setattr(builds, "kept_since", lambda data, docker, *rest: report(
        data, lambda *argv: run(docker, *argv), *rest))
    roll_back_past_a_proxy_build(machine, release, tmp_path, monkeypatch,
                                 {"web": SHOP}, base=SHOP)  # fmt: skip
    out, ok = capsys.readouterr().out, fail is None
    assert (f"Pulled by a build of 0.2.0, and kept: image {SHOP[7:19]}" in out) == ok
    assert (f"docker rmi {SHOP}\n" in out) == ok != ("cannot tell" in out)
    assert out.count("docker rmi") == 2 * ok and len(calls) == (28 if ok else fail)


def unread(name):
    return lambda data: (data / name).write_text("{\"cut")


def spoilt(name, *path):  # a record JSON still reads, with a value of another type
    def spoil(data):
        record = json.loads((data / name).read_text())
        (record[path[0]] if len(path) > 2 else record)[path[-2]] = path[-1]
        (data / name).write_text(json.dumps(record))
    return spoil


def failing(name):  # a read the kernel refuses
    return lambda data: (data / name).unlink() or (data / name).mkdir()


@pytest.mark.parametrize("spoil", [
    unread("images.json"), unread("built.json"), spoilt("images.json", "upgrade", 0),
    failing("built.json"),
    failing("images.json"), spoilt("images.json", "by", "0.2.0", "sha256:" + "p" * 64),
    spoilt("images.json", "by", "0.2.0", [7]), spoilt("images.json", "by", ["0.2.0"]),
    spoilt("images.json", "upgrade", "from", 1), spoilt("images.json", "made", 7),
    spoilt("images.json", "pulled", {"a": "b"}), spoilt("built.json", EGRESS, "x"),
])  # fmt: skip
def test_a_rollback_that_cannot_read_what_was_built_since_names_none(
    machine, release, tmp_path, capsys, monkeypatch, spoil
):
    engine = roll_back_past_a_proxy_build(machine, release, tmp_path, monkeypatch,
                                          spoil=spoil)  # fmt: skip
    out = capsys.readouterr().out
    assert out.count("hostbox cannot tell which images 0.2.0 built") == 1
    assert "Built by" not in out and "docker rmi" not in out
    assert not [argv for argv in engine.calls if argv[1:3] == ("rmi", "--no-prune")]
    said = [" ".join(argv) for argv in engine.calls if argv[0] == "systemctl"]
    assert said[1] == "systemctl stop hostboxd" and engine.running  # started again


@pytest.mark.parametrize("spoil", [unread("images.json"), failing("images.json")])
def test_an_upgrade_that_cannot_read_its_record_leaves_it_and_no_mark(tmp_path, spoil):
    (tmp_path / "images.json").write_text("{}")
    (tmp_path / "built.json").write_text('{"hostbox-egress:o": 1}')  # nor reads this
    spoil(tmp_path)
    builds.upgrading(tmp_path, "0.1.0", "0.2.0")
    assert isinstance(builds.since(tmp_path, "0.1.0", "0.2.0"), str)  # cannot tell
    assert (r := tmp_path / "images.json").is_dir() or r.read_text() == '{"cut'


def test_a_second_upgrade_to_a_release_still_names_what_it_built_the_first_time(
    machine, release, tmp_path, capsys, monkeypatch
):
    engine, box = build_proxy_pulling(machine, release, {})
    engine.archive, newer = "bbbbbbbbbbbb", release_at(tmp_path / "newer", *NEWER)
    (manifest := tmp_path / "0.2.0/release/manifest.json").parent.mkdir(parents=True)
    manifest.write_text('{"version": "0.2.0"}')  # beside the interpreter that runs
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "0.2.0"))
    host.upgrade(box, newer, FACTS)
    build(engine, machine.root / "var/lib/hostbox")
    for _ in range(2):
        capsys.readouterr()
        assert host.rollback(box) == "0.1.0"
        out = capsys.readouterr().out
        assert f"Built by 0.2.0, and kept: image {PROXY_B[7:19]}" in out
        assert out.count("Built by") == 1 and EGRESS not in out
        host.upgrade(box, newer, FACTS)


@pytest.mark.parametrize("held", ["its proxy tag", "a container", "its template"])
def test_a_rollback_names_no_image_the_release_it_returns_to_runs_from(
    machine, release, tmp_path, capsys, monkeypatch, held
):
    proxy, step = "sha256:" + "c" * 64, "sha256:" + "5" * 64
    using = {"hostbox-egress-1": proxy} if held == "a container" else {}
    engine, box = build_proxy_pulling(machine, release, {}, using)
    engine.archive, engine.parents = "bbbbbbbbbbbb", {proxy: step}
    host.upgrade(box, release_at(tmp_path / "b", *NEWER), FACTS)
    monkeypatch.setattr(builds, "running", lambda: "0.2.0")
    data, opt = machine.root / "var/lib/hostbox", machine.root / "opt/hostbox/0.1.0"
    same = egress.tag(next(opt.glob("lib/python*/site-packages/hostbox/egress")))
    build(engine, data, same if "proxy" in held else EGRESS_B, [proxy, step],
          rooted=False)  # one tag, as both releases' proxy sources match
    builds.made(data, "aaaaaaaaaaaa")  # as a build of 0.2.0 first records 0.1.0's base
    assert host.rollback(box) == "0.1.0"
    out = capsys.readouterr().out
    assert "image aaaaa." not in out and "cannot tell" not in out
    assert out.count("docker rmi") == 2 * (held == "its template")


def test_a_built_templates_latest_stays_on_its_build_through_a_rollback_and_back(
    machine, release, tmp_path
):
    """No release carries dev, so neither the rollback nor the upgrade after it moves
    its `latest`: the older release creates on the newer build, and a purge puts the
    tag back on the dev the older release built."""
    engine, box = engine_box(machine, [OLD, NEW], {f"{DEV}:latest": OLD})
    host.install(box, release, FACTS)
    engine.archive = "bbbbbbbbbbbb"
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, FACTS)
    data = machine.root / "var/lib/hostbox"
    builds.made(data, NEW)
    built = [f"{DEV}:latest", f"{DEV}:{NEW[7:19]}"]
    builds.note(data, built, NEW, lambda tag: engine.tags.get(tag, ""))
    engine.tags |= dict.fromkeys(built, NEW)
    host.rollback(box)
    assert engine.tags[f"{DEV}:latest"] == NEW
    host.upgrade(box, newer, FACTS)
    assert engine.tags[f"{DEV}:latest"] == NEW
    purge(box)
    assert engine.tags[f"{DEV}:latest"] == OLD


def test_an_engine_that_stops_answering_hides_no_image_and_offers_no_removal():
    from hostbox.host import builds
    from hostbox.host.box import Failed

    def half(*argv):
        if argv[0] == "ps":
            raise Failed("daemon disconnected")
        return f"sha256:{'1' * 64} hostbox-template-dev:latest\n"

    said = "\n".join(builds.labelled(half, set(), set()))
    assert "111111111111 hostbox-template-dev:latest" in said
    assert "whether a container uses it is unknown" in said and "docker rmi" not in said

    def none(*argv):
        raise Failed("daemon disconnected")

    (line,) = builds.labelled(none, set(), set())
    assert "did not answer" in line and "label=hostbox.template" in line


class Held(Labelled):
    """A build's steps, each the parent of the next, and a container using the last
    while `holder` is there: the engine keeps its last tag and refuses its id."""

    def __init__(self, root, chain, holder):
        super().__init__(root, {}, chain)
        self.chain, self.holder = chain, holder

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[:2] == ("docker", "rmi") and self.holder in self.containers:
            image, last = self.find(argv[-1]), self.chain[-1]
            if image == last and list(self.tags.values()).count(last) < 2 + (
                argv[-1] == last
            ):
                raise Failed("conflict: container 1f is using its referenced image")
        if argv[1:3] == ("rmi", "--no-prune") and argv[-1] in self.chain[:-1]:
            if self.chain[self.chain.index(argv[-1]) + 1] in self.ids:
                raise Failed(f"conflict: unable to delete {argv[-1][7:19]} (cannot be "
                             "forced) - image has dependent child images")  # fmt: skip
        return super().__call__(argv)


def test_a_purge_names_each_recorded_image_left_after_its_holder_with_the_command(
    machine, release, tmp_path, capsys
):
    """dev built on the newer release, held after a rollback by the older release's
    hostboxd with a holder that names no install, an upgrade again, and a purge."""
    steps, version = [STEP1, STEP2, SHOP], f"{DEV}:{NEW[7:19]}"
    holder = f"hostbox-hold-dev-{NEW[7:19]}"
    engine = Held(machine.root, [*steps, NEW], holder)
    box = Box(root=engine.root, run=engine, ready=lambda: None, gid=engine.gid)
    host.install(box, release, FACTS)
    engine.tags[f"{DEV}:latest"] = OLD  # the older release's build, with no record
    engine.ids.add(OLD)
    engine.archive = "bbbbbbbbbbbb"
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, FACTS)
    data = machine.root / "var/lib/hostbox"
    for image in [*steps, NEW]:
        builds.made(data, image)
    builds.note(data, [f"{DEV}:latest", version], NEW, lambda t: engine.tags.get(t, ""))
    engine.tags |= {f"{DEV}:latest": NEW, version: NEW}
    latest = []
    for step in (lambda: host.rollback(box), lambda: host.upgrade(box, newer, FACTS)):
        step()
        engine.containers.add(holder)  # the older release's hostboxd made it
        latest.append(engine.tags[f"{DEV}:latest"])
    assert latest == [NEW, NEW]  # only a build moves the `latest` of a built template
    capsys.readouterr()
    purge(box)
    assert engine.tags[f"{DEV}:latest"] == OLD and {*steps, NEW} <= engine.ids
    lines = capsys.readouterr().out.splitlines()
    held = next(i for i, x in enumerate(lines) if x.startswith("Holders an older"))
    assert holder in lines[held]
    rows = lines[held + 1 :]
    assert f"  {NEW[7:19]} {version}: it carries the tag {version}." in rows
    child = "image has dependent child images"
    refused = f"conflict: unable to delete {SHOP[7:19]} (cannot be forced) - {child}"
    assert f"  {SHOP[7:19]} untagged: {refused}." in rows
    rmi = f"docker rmi --no-prune {version} {SHOP} {STEP2} {STEP1}"
    assert any(x.endswith(f"these 4 images go: {rmi}") for x in rows)
    assert not [x for x in lines if x.startswith("Image ")]


def test_a_kept_line_says_what_the_engine_said_and_names_no_holder_that_is_not_there(
    machine, release, capsys
):
    engine, box = holding(machine, {})
    host.install(box, release, FACTS)
    engine.tags["shop:1"] = "aaaaaaaaaaaa"  # the owner's, given since
    purge(box)
    out = capsys.readouterr().out
    (kept,) = [x for x in out.splitlines() if x.startswith("Kept base aaaaaaaaaaaa")]
    said = "conflict: aaaaaaaaaaaa is referenced in multiple repositories"
    assert f"the engine refused to remove it: {said}." in kept
    assert "hostbox-hold-" not in kept and "container" not in kept
    tags = "hostbox-template-base:latest shop:1"
    rmi = "Once nothing needs it: docker rmi hostbox-template-base:latest."
    assert f"It carries the tags {tags}. {rmi}" in kept  # never the owner's tag


def test_what_stays_is_named_without_an_owners_tag_or_the_engines_control_bytes(
    machine, capsys
):
    image, shop = "sha256:" + "6" * 64, "sha256:" + "7" * 64
    tags = {image: ["hostbox-template-dev:666666666666", "shop:1"], shop: ["shop:2"]}

    def docker(*argv):
        return json.dumps(tags[argv[-1]]) if "--format" in argv else argv[-1]

    rows = builds.staying(docker, {shop: "", image: ""}, machine.root)
    assert rows[-1].endswith("docker rmi --no-prune hostbox-template-dev:666666666666")
    assert any("shop:2" in row and "not hostbox's" in row for row in rows)
    _, box = holding(machine, {})
    host.say_kept(box, Path("dev/abc"), "no\x1b[2J\r\nway " + "x" * 5000, [])
    out = capsys.readouterr().out
    assert "\x1b" not in out and out.count("\n") == 1 and len(out) < 700
    assert "could not read its tags" in out and "docker rmi" not in out  # unread


def test_a_purge_on_firecracker_names_no_image_it_has_no_record_of(
    machine, tmp_path, monkeypatch, capsys
):
    """Another's images with hostbox's label, on an engine the install loaded none
    into: a Firecracker install has no record of them, so they are not its to name."""
    monkeypatch.setattr(boot, "failure", lambda release: None)
    others = [f"sha256:{n:064x}" for n in range(0x80, 0x80 + 89)]
    engine, box = engine_box(machine, [OLD, *others], {f"{DEV}:latest": OLD})
    engine.containers.add("hostbox-hold-dev-111111111111")
    vm = vm_release_at(tmp_path / "vm")
    host.install(box, vm, FACTS, Options(runtime="firecracker"))
    purge(box)
    out = capsys.readouterr().out
    assert {OLD, *others} <= engine.ids and OLD[7:19] not in out
    assert "hostbox's label" not in out and "untagged" not in out
    assert "Holders" not in out and "docker rmi" not in out


class Parent(Engine):
    """The engine keeps the base as the parent of an image the legacy builder made on
    it: it refuses the base's id, for its holder or for that child, and a tag removed
    leaves the image. Its parent names the base, as that builder records it."""

    CHILD = "conflict: unable to delete aaaaaaaaaaaa (cannot be forced) - image has \
dependent child images"
    HELD = "conflict: unable to delete aaaaaaaaaaaa (must be forced) - image is being \
used by stopped container 1762e95e0e42"

    def __init__(self, root, refusal):
        super().__init__(root, {})
        self.refusal, self.ids = refusal, {DEV_OLD}

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[1:4] == ("image", "ls", "-aq"):
            return "".join(f"{image}\n" for image in sorted(self.ids))
        if argv[1:4] == ("image", "inspect", "--format") and "Parent" in argv[4]:
            if argv[4] != '{{.Id}} {{index . "Parent"}}':  # a loaded image has none
                raise Failed('map has no entry for key "Parent"')
            parent = {DEV_OLD: "aaaaaaaaaaaa"}
            return "".join(f"{x} {parent.get(x, '<no value>')}\n" for x in argv[5:])
        return super().__call__(argv)

    def untag(self, ref):
        if ref == "aaaaaaaaaaaa":
            raise Failed(f"docker rmi {ref} failed: Error response from daemon: "
                         f"{self.refusal}")  # fmt: skip
        self.tags.pop(ref, None)


DEV_OLD = "sha256:" + "8" * 64  # an older release's dev, which no record names


@pytest.mark.parametrize("refusal", [Parent.CHILD, Parent.HELD])
def test_the_base_an_image_is_built_on_is_named_without_a_command_that_cannot_free_it(
    machine, release, capsys, refusal
):
    engine = Parent(machine.root, refusal)
    box = Box(root=engine.root, run=engine, ready=lambda: None, gid=engine.gid)
    host.install(box, release, FACTS)
    purge(box)
    out = capsys.readouterr().out
    (kept,) = [x for x in out.splitlines() if x.startswith("Kept base aaaaaaaaaaaa")]
    assert f"the engine refused to remove it: {refusal}." in kept
    assert kept.endswith(
        "An image built on it, which no record says this install made, stays, and "
        "keeps it as its parent, so removing its tag would not free it."
    )
    assert "docker rmi" not in kept and "aaaaaaaaaaaa" in engine.ids
