"""A purge names each image with hostbox's label that it leaves, and a rollback what
the builds since the upgrade made, which a purge by the older release may not read."""

import json

from install_fakes import FACTS, release_at
from test_purge_own import Engine, purge

from hostbox.host import builds
from hostbox.host import install as host
from hostbox.host.box import Box, Failed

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
    machine, release, tmp_path, capsys
):
    engine, box = engine_box(machine, [NEW, STEP1, STEP2])
    host.install(box, release, FACTS)
    engine.archive = "bbbbbbbbbbbb"
    host.upgrade(box, release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb"), FACTS)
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
    assert json.loads((data / "images.json").read_text())["images"] == [NEW]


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
