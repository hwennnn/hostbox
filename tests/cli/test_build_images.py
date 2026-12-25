"""A Docker build on an install records each image it makes, by id, as it is made,
the purge removes those alone, and the build has hostboxd reclaim the versions of its
template that nothing names, saying what stays and why."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from test_template_firecracker import HOSTBOXD, host, release  # noqa: F401
from test_template_sources import PINNED

from hostbox.api.app import create_app
from hostbox.cli import template
from hostbox.cli.main import main
from hostbox.daemon import host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.host import builds
from hostbox.host.box import Failed
from hostbox.host.own import CONFIG
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

BASE, CACHED, FOREIGN = "a" * 64, "b" * 64, "f" * 64
NEW = ["c" * 64, "d" * 64, "e" * 64]
# Each image by id, with its parent: FOREIGN is another tool's, on an image of its own.
ENGINE = {BASE: "", CACHED: BASE, NEW[0]: CACHED, NEW[1]: NEW[0], NEW[2]: NEW[1],
          FOREIGN: "9" * 64}  # fmt: skip
FAKE = """\
import sys
argv, have = sys.argv[1:], {have!r}
BEGAN, OLD = {began!r}, {old!r}
if argv[:2] == ["images", "-a"]:
    print("\\n".join("sha256:" + x for x in {listed!r}))
elif argv[0] == "build":
    print({said!r}, flush=True)
    sys.exit({code})
elif argv[:2] == ["image", "inspect"]:
    ref = {{"base": {base!r}, "hostbox-template-base": {base!r}, "t": {last!r}}}
    ref = ref.get(argv[-1], argv[-1])
    found = [x for x in have if x.startswith(ref.removeprefix("sha256:"))]
    if not found:
        sys.exit("Error response from daemon: No such image: " + argv[-1])
    if "Parent" in argv[-2] and not have[found[0]]:  # as the engine refuses it
        sys.exit("template: map has no entry for key \\"Parent\\"")
    made = [{fresh!r}.get(found[0], OLD)] * ("Created" in argv[-2])
    parent = ["sha256:" + have[found[0]]] * ("Parent" in argv[-2])
    print("sha256:" + found[0], *made, *parent)
elif argv[0] == "info":
    print(BEGAN)
"""
# The engine's clock as the build starts, in its zone, and an image's Created in UTC.
BEGAN, OLD = "2026-11-29T04:00:00.5-08:00", "2026-11-10T18:19:25.8Z"
NOW = "2026-11-29T12:00:01.25Z"


def said(*ids: str, cached: int = 0) -> str:
    run = " ---> Running in 01\n ---> Removed intermediate container 01\n"
    steps = [(" ---> Using cache\n" if n < cached else run) + f" ---> {x[:12]}"
             for n, x in enumerate(ids)]  # fmt: skip
    return "\n".join([f"Step 1/4 : FROM base\n ---> {BASE[:12]}", *steps])


def fake_docker(folder: Path, says: str, listed: list[str], code: int = 0,
                fresh: tuple = ()) -> None:  # fmt: skip
    """`fresh` are the images the engine made after the build began."""
    body = FAKE.format(have=ENGINE, listed=listed, said=says, code=code, base=BASE,
                       last=NEW[2], fresh=dict.fromkeys(fresh, NOW), began=BEGAN,
                       old=OLD)  # fmt: skip
    (script := folder / "docker").write_text(f"#!{sys.executable}\n{body}")
    script.chmod(stat.S_IRWXU)


@pytest.fixture
def install(tmp_path, monkeypatch):
    (installed := tmp_path / "release").mkdir()
    (installed / "manifest.json").write_text("{}")
    monkeypatch.setattr(template, "RELEASE", installed)
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()  # as the build's record makes it
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    (file := tmp_path / "Dockerfile").write_text("FROM base\n")
    return tmp_path, file


def recorded(folder: Path) -> list[str]:
    return json.loads((folder / "data/images.json").read_text())["images"]


def test_each_image_a_build_makes_is_recorded_and_none_it_reused(install):
    folder, file = install
    fake_docker(folder, said(CACHED, *NEW, cached=1), [BASE, CACHED])
    made = template.image("shop", "t", "hostbox.template=shop", file)
    assert made == f"sha256:{NEW[2]}"
    assert recorded(folder) == [f"sha256:{x}" for x in NEW]


def test_a_build_that_dies_has_recorded_what_it_made_so_far(install):
    folder, file = install
    fake_docker(folder, said(CACHED, NEW[0], cached=1), [BASE, CACHED], code=137)
    with pytest.raises(subprocess.CalledProcessError):
        template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{NEW[0]}"]


def test_an_id_the_build_prints_is_recorded_only_when_the_engine_chains_it(install):
    """A RUN can print what the builder prints: another tool's image, made after the
    listing, is not this build's, so it is not recorded and the purge leaves it."""
    folder, file = install
    printed = f"\n ---> {FOREIGN[:12]}\n ---> 0badc0ffee00"  # and an id of nothing
    says = said(CACHED, NEW[0], cached=1) + printed
    fake_docker(folder, says, [BASE, CACHED], code=1)
    with pytest.raises(subprocess.CalledProcessError):
        template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{NEW[0]}"]
    engine = Engine({f"sha256:{NEW[0]}": ("", 0, 0), f"sha256:{FOREIGN}": ("", 0, 0)})
    builds.unmade(folder / "data", engine)
    assert engine.removed == [f"sha256:{NEW[0]}"]


def test_a_rerun_records_what_a_killed_build_made_before_it_said_so(install):
    """Killed after the engine made NEW[0] but before its id was read: the rerun takes
    it from the cache, chained to the base, and not there before the first build."""
    folder, file = install
    fake_docker(folder, said(CACHED, cached=1), [BASE, CACHED], code=137)
    with pytest.raises(subprocess.CalledProcessError):
        template.image("shop", "t", "hostbox.template=shop", file)
    fake_docker(folder, said(CACHED, *NEW, cached=2), [BASE, CACHED, NEW[0]])
    template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{x}" for x in NEW]


GO, STAGE, OTHER = "1" * 64, ["2" * 64, "3" * 64], "9" * 64
ENGINE |= {GO: "", STAGE[0]: GO, STAGE[1]: STAGE[0], OTHER: ""}  # FOREIGN on OTHER
STAGES = "ARG GO=golang\nFROM $GO AS build\nRUN a\nRUN b\nFROM base\nCOPY --from=build"


def staged(printed: str = "") -> str:
    """As the legacy builder prints a build whose first stage's FROM takes an ARG:
    the line as written, then the id of the image it resolved to."""
    lines = ["Step 1/9 : ARG GO=golang", "Step 2/9 : FROM $GO AS build",
             f" ---> {GO[:12]}", "Step 3/9 : RUN a", f" ---> {STAGE[0][:12]}",
             "Step 4/9 : RUN b", f" ---> Running in 01{printed}",
             f" ---> {STAGE[1][:12]}", "Step 5/9 : FROM base", f" ---> {BASE[:12]}",
             "Step 6/9 : COPY --from=build", f" ---> Using cache\n ---> {CACHED[:12]}",
             *(f"Step {n}/9 : X\n ---> {x[:12]}" for n, x in enumerate(NEW, 7))]
    return "\n".join(lines)


def test_each_stage_is_on_what_the_engine_resolved_its_from_to(install):
    """No ARG is read: the image after a FROM step's line is the stage's base, so the
    first stage's steps, made during this build, are the build's, and the image it
    pulled is not."""
    folder, file = install
    file.write_text(STAGES)
    fake_docker(folder, staged(), [BASE, CACHED, GO, OTHER], fresh=STAGE)
    template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{x}" for x in [*STAGE, *NEW]]


def test_a_step_on_a_printed_base_made_before_the_build_is_not_the_builds(install):
    """A cache hit on another tool's step, or an older build's, on an image that only
    output names: not recorded. Steps on the base hostbox passes are, made when they
    may: a killed build's, which the rerun takes from the cache."""
    folder, file = install
    file.write_text(STAGES)
    fake_docker(folder, staged(), [BASE, CACHED, GO, OTHER])
    template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{x}" for x in NEW]


def lie() -> str:
    """A RUN prints the next step's FROM line with another's image and its child."""
    return f"\nStep 5/9 : FROM other\n ---> {OTHER[:12]}\n ---> {FOREIGN[:12]}"


def test_a_from_line_a_run_prints_takes_nothing_made_before_the_build(install):
    folder, file = install
    file.write_text(STAGES)
    fake_docker(folder, staged(lie()), [BASE, CACHED, GO, OTHER], fresh=STAGE)
    template.image("shop", "t", "hostbox.template=shop", file)
    assert recorded(folder) == [f"sha256:{x}" for x in [*STAGE, *NEW]]
    engine = Engine({f"sha256:{FOREIGN}": (f"sha256:{OTHER}", 0, 0)})
    builds.unmade(folder / "data", engine)
    assert engine.removed == [] and f"sha256:{FOREIGN}" in engine.images


def test_a_from_line_a_run_prints_takes_what_another_made_during_the_build(install):
    """The limit, as runtime.md states it: an untagged image another tool made on the
    named image while this build ran is taken as the build's."""
    folder, file = install
    file.write_text(STAGES)
    fake_docker(folder, staged(lie()), [BASE, CACHED, GO, OTHER],
                fresh=(*STAGE, FOREIGN))  # fmt: skip
    template.image("shop", "t", "hostbox.template=shop", file)
    assert f"sha256:{FOREIGN}" in recorded(folder)


class Engine:
    """Images with a parent, tags, and containers, as `docker rmi` without force
    treats them: it refuses an image with a child, a tag, or a container."""

    def __init__(self, images: dict[str, tuple[str, int, int]]):
        self.images, self.removed = images, []

    def __call__(self, *argv: str) -> str:
        image = argv[-1]
        if image not in self.images:
            raise Failed(f"docker {' '.join(argv)} failed: No such image: {image}")
        parent, tags, containers = self.images[image]
        if argv[:2] == ("image", "inspect") and argv[-2] == builds.JSON:
            return json.dumps([f"shop:{n}" for n in range(tags)]) + "\n"
        if argv[:2] == ("image", "inspect"):
            return f"{tags}\n"
        assert argv[:2] == ("rmi", "--no-prune"), argv
        if any(p == image for p, *_ in self.images.values()):
            raise Failed(f"conflict: unable to delete {image} (has a child image)")
        if containers:
            raise Failed(f"conflict: unable to delete {image} (stopped container 1f)")
        assert not tags, "an image with a tag is never removed by id"
        del self.images[image]
        self.removed.append(image)
        return ""


def test_the_purge_removes_children_first_and_names_what_stays(tmp_path):
    ours = {"A": ("", 0, 0), "B": ("A", 0, 0), "C": ("B", 0, 0), "T": ("", 1, 0)}
    engine = Engine(ours | {"K": ("", 0, 1), "Y": ("", 0, 0)})
    listed = {"images": ["A", "B", "C", "T", "K", "G"]}
    (tmp_path / "images.json").write_text(json.dumps(listed))
    said = builds.unmade(tmp_path, engine)
    assert engine.removed == ["C", "B", "A"] and "Y" in engine.images
    assert json.loads((tmp_path / "images.json").read_text()) == {"images": ["T", "K"]}
    assert said == {
        "T": "it carries a tag.",
        "K": "conflict: unable to delete K (stopped container 1f)",
    }


def test_gc_says_why_each_version_it_could_not_remove_stays(tmp_path):
    store = Store(tmp_path / "hostbox.sqlite3")
    versions = [Template(id="dev", version=v, digest=f"sha256:{v}", desktop=False,
                         min_mem_mib=256) for v in ("d1", "d2", "d3")]  # fmt: skip
    runtime = FakeRuntime(Capabilities(False, False, False, False, 0),
                          store.meta.install_id, templates=versions)  # fmt: skip
    plain = runtime.remove_template

    async def refusing(template_id, digest):
        if digest == "sha256:d1":
            raise base.RuntimeUnavailable("the engine kept it: image has children")
        return await plain(template_id, digest)

    runtime.remove_template = refusing
    from fastapi.testclient import TestClient

    headers = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
    with TestClient(create_app(store, runtime, host_from({}), "hbo_t"),
                    headers=headers) as client:  # fmt: skip
        got = client.post("/v1/admin/gc", json={"templates": ["dev"]}).json()
    store.close()
    assert [x["version"] for x in got["removed"]["templates"]] == ["d2"]
    reason = "the engine kept it: image has children"
    assert got["kept"] == [{"id": "dev", "version": "d1", "reason": reason}]


def test_a_docker_build_has_hostboxd_reclaim_and_says_what_stays(host, capsys):  # noqa: F811
    _, docker, box, *_ = host
    docker.tags["hostbox-template-base:aaaaaaaaaaaa"] = PINNED  # as an install loads it
    box.at(CONFIG).write_text('runtime = "docker"\n')
    gone = [{"id": "dev", "version": "0123456789ab", "bytes": 2**20}]
    kept = [{"id": "dev", "version": "ba9876543210", "reason": "its image has a child"}]
    HOSTBOXD["answer"] = {"removed": {"templates": gone}, "kept": kept}
    HOSTBOXD["templates"] = [version("dev", "ba9876543210"),
                             version("dev", "777777777777", 2, 1),
                             version("shop", "888888888888", 1),
                             version("dev", "999999999999", 3)]  # fmt: skip
    try:
        assert main(["template", "build", "dev"]) == 0
    finally:
        HOSTBOXD["answer"], HOSTBOXD["templates"] = None, []
    asked = {"disks": False, "snapshots": False, "templates": ["dev"]}
    assert [x[2] for x in HOSTBOXD["sent"]] == [asked]
    err = capsys.readouterr().err
    assert "removed template dev 0123456789ab (1 MiB)" in err
    assert "Kept template dev ba9876543210: its image has a child." in err
    assert "Kept template dev 777777777777: used by 2 machines, 1 snapshot." in err
    assert "999999999999" not in err and "shop" not in err


def version(id: str, version: str, machines: int = 0, snapshots: int = 0) -> dict:
    return {"id": id, "version": version, "machines": machines, "snapshots": snapshots}


class Answering:
    def __init__(self, answer, listing):
        self.answer, self.listing, self.asked = answer, listing, []

    def gc(self, *kinds):
        self.asked.append(kinds)
        return self.answer

    def request(self, method, path):
        assert (method, path) == ("GET", "/v1/templates")
        return {"templates": self.listing}


def test_admin_gc_says_why_each_older_version_stays(capsys):
    from argparse import Namespace

    from hostbox.cli.commands import gc

    kept = [{"id": "dev", "version": "d1", "reason": "its image has a child"}]
    answer = {"removed": {"disks": [], "snapshots": [], "templates": []},
              "orphans": {"disks": [], "snapshots": [], "templates": []},
              "kept": kept}  # fmt: skip
    listing = [version("base", "b1"), version("base", "b2", 1), version("dev", "d1"),
               version("dev", "d2", 0, 1), version("dev", "d3"),
               version("shop", "s1", 1), version("shop", "s2")]  # fmt: skip
    client = Answering(answer, listing)
    gc(client, Namespace(yes=True, disks=False, snapshots=False, templates=True,
                         json=False))  # fmt: skip
    assert capsys.readouterr().out.splitlines() == [
        "Kept template dev d1: its image has a child.",
        "Kept template base b1: only an upgrade removes a version of base.",
        "Kept template dev d2: used by 0 machines, 1 snapshot.",
        "Kept template shop s1: used by 1 machine, 0 snapshots.",
    ]
    gc(client, Namespace(yes=False, disks=False, snapshots=False, templates=True,
                         json=False))  # fmt: skip
    assert capsys.readouterr().out.strip() == "No orphans."


def test_admin_gc_lists_each_orphan_with_the_bytes_it_holds(capsys):
    from argparse import Namespace

    from hostbox.cli.commands import gc

    answer = {"removed": {"disks": [], "snapshots": [], "templates": []},
              "orphans": {"disks": ["m_1"], "snapshots": ["sn_1"], "templates": []},
              "orphanBytes": {"m_1": 3 * 2**20, "sn_1": 2**31},
              "kept": [{"id": "sn_2", "reason": "a container mounts it"}]}  # fmt: skip
    gc(Answering(answer, []), Namespace(yes=False, disks=False, snapshots=False,
                                        templates=False, json=False))  # fmt: skip
    assert capsys.readouterr().out.splitlines()[:3] == [
        "kept sn_2: a container mounts it",
        "orphan disk m_1 (3 MiB)", "orphan snapshot sn_1 (2.0 GiB)",
    ]
