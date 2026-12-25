"""On a Firecracker install with Docker, `hostbox template build` makes a root the
runtime lists, from the release's base, export tools, and guest agent, each checked
against its manifest, with no checkout."""

import asyncio
import hashlib
import json
import os
import re
import subprocess
import tarfile
import uuid
from contextlib import nullcontext

import httpx
import pytest
from test_template_sources import (  # noqa: F401
    MOVED,
    OWNERS,
    PINNED,
    RELEASES,
    REPO,
    building,
    owners,
    release,
)

from hostbox.cli import template
from hostbox.cli.host import URL
from hostbox.cli.main import main
from hostbox.client.client import Client
from hostbox.dirs import INSTALL, Dirs
from hostbox.host.box import Box
from hostbox.host.own import CONFIG, DATA, DATABASE, TEMPLATES, TOKEN
from hostbox.lock import hold
from hostbox.runtime.firecracker import FirecrackerRuntime

AGENT = b"\x7fELF the release's hostbox-agent"


@pytest.fixture
def host(release, tmp_path, monkeypatch):  # noqa: F811
    folder, docker = release
    (folder / "templates/hostbox-agent").write_bytes(AGENT)
    tools = folder / "templates/source/export.tar"
    with tarfile.open(tools, "w") as archive:
        archive.add(REPO / "templates/export", arcname="export")
        archive.add(REPO / "templates/base/snapshot.sh", arcname="base/snapshot.sh")
    manifest = json.loads((folder / "manifest.json").read_text())
    vm = {"agent": "templates/hostbox-agent", "tools": "templates/source/export.tar"}
    for name, file in vm.items():
        digest = hashlib.sha256((folder / file).read_bytes()).hexdigest()
        manifest.setdefault("vm", {})[name] = {"file": file, "sha256": digest}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    box = Box(ready=lambda: None, root=tmp_path / "root")
    box.at(TEMPLATES).mkdir(parents=True)
    box.at(DATABASE).touch()
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(box.at(DATA)))
    box.at(CONFIG).parent.mkdir(parents=True)
    box.at(CONFIG).write_text('runtime = "firecracker"\n')
    monkeypatch.setattr(template, "target", lambda: box)
    monkeypatch.setattr(template, "as_root", lambda: None)
    loaded = []

    def load(_box, template_id, named=None):
        loaded.append(template_id)
        docker.tags["hostbox-template-base:aaaaaaaaaaaa"] = PINNED
        docker.tags[named or "hostbox-template-base:latest"] = PINNED  # as it loads

    monkeypatch.setattr(template, "add_named_template", load)
    exports = []

    def export(template_id, agent, output, helper=None, ref=None, run=""):
        assert agent.read_bytes() == AGENT and agent.stat().st_mode & 0o111
        tools = {v for t, v in docker.tags.items() if t.startswith("hostbox-export-")}
        assert helper in tools and ref.startswith("hostbox-candidate-")
        exports.append(template_id)
        said = b"hostbox:1024".ljust(16, b"\0")
        output.write_bytes(bytes(1144) + said + bytes([len(exports)]) * 64)

    monkeypatch.setattr(template, "export", export)
    box.at(TOKEN).write_text("hbo_owner")
    monkeypatch.setenv("HOSTBOX_URL", "https://unrelated-host.invalid")
    monkeypatch.setenv("HOSTBOX_TOKEN", "hba_elsewhere")
    monkeypatch.setattr(Client, "from_env", lambda: pytest.fail("names another host"))
    real, mock = httpx.Client, {"transport": httpx.MockTransport(answering)}
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(**kw | mock))
    monkeypatch.setattr(Client, "_plainly", Client._through_httpx)
    monkeypatch.setitem(HOSTBOXD, "sent", [])
    del docker.tags["hostbox-template-base:aaaaaaaaaaaa"]
    # Only the transport is fake. Reclaim still verifies the installed daemon.
    where = Dirs(*(box.at(str(path)) for path in INSTALL))
    where.run.mkdir(parents=True, mode=0o700)
    fd = hold(where.run / "hostboxd.pid")
    assert fd is not None
    try:
        where.publish(URL)
        yield folder, docker, box, loaded, exports
    finally:
        os.close(fd)


HOSTBOXD = {"answer": None, "sent": []}


def answering(request):
    """Ends every request a build sends, so no test reaches a real hostboxd."""
    if request.method == "GET":  # the listing that names what stays, and why
        return httpx.Response(200, json={"templates": HOSTBOXD.get("templates", [])})
    said = request.url, request.headers.get("authorization")
    HOSTBOXD["sent"].append((str(said[0]), said[1], json.loads(request.content)))
    if HOSTBOXD["answer"] is None:
        raise httpx.ConnectError("refused", request=request)
    return httpx.Response(200, json=HOSTBOXD["answer"])


def listed(box):
    runtime = FirecrackerRuntime("ours", box.at(DATA), "/usr/bin/true", "/usr/bin/true")
    return asyncio.run(runtime.list_templates())


def test_a_build_on_firecracker_gives_a_root_the_runtime_lists(host, capsys):
    folder, docker, box, loaded, exports = host
    assert main(["template", "build", "dev"]) == 0
    out, err = capsys.readouterr()
    [found] = listed(box)
    assert (found.id, found.min_mem_mib, found.desktop) == ("dev", 1024, False)
    root = box.at(f"{TEMPLATES}/dev-{found.digest.removeprefix('sha256:')}.ext4")
    assert found.digest == "sha256:" + hashlib.sha256(root.read_bytes()).hexdigest()
    assert out.strip() == found.digest and f"dev {found.version}" in err
    assert loaded == ["base"] and exports == ["dev"]
    assert root.stat().st_mode & 0o777 == 0o644
    assert {tag for tag in docker.tags if "dev" in tag or "export" in tag} == set(KEPT)
    assert not [p for p in box.at(DATA).iterdir() if p.name.startswith(".export-")]


def test_a_build_moves_or_removes_no_tag_it_did_not_make(host, capsys):
    _, docker, box, loaded, _ = host
    before = dict(docker.tags)
    assert main(["template", "build", "dev"]) == 0 and loaded == ["base"]
    [digest] = {call[-1] for call in docker.calls if call[0] == "create"}
    tools = docker.tags[KEPT[1]]
    assert docker.tags == before | {"hostbox-template-base:aaaaaaaaaaaa": PINNED} | {
        KEPT[0]: digest, KEPT[1]: tools}
    short = digest.removeprefix("sha256:")[:12]
    docker.tags |= {
        "hostbox-template-dev:latest": digest, f"hostbox-template-dev:{short}": digest,
        "hostbox-template-dev:mine": MOVED, "hostbox-export-tools:latest": MOVED,
    }  # fmt: skip
    before = dict(docker.tags)
    assert main(["template", "build", "dev"]) == 0
    assert docker.tags == before  # and a rebuild is a new root beside the old:
    assert len({x.digest for x in listed(box) if x.id == "dev"}) == 2


FAILS = {"build": ("build", 1), "check": ("create", 1), "tools": ("build", 2)}


@pytest.mark.parametrize("point", [*FAILS, "export", "interrupt"])
def test_a_failed_build_leaves_every_tag_as_it_was(host, point, monkeypatch, capsys):
    _, docker, box, _, _ = host
    docker.tags["hostbox-template-base:aaaaaaaaaaaa"] = PINNED
    docker.tags |= {f"hostbox-template-dev:{tag}": MOVED for tag in ("latest", "b")}
    before, seen = dict(docker.tags), []

    def failing(*argv, text=True, step=None):
        seen.append(argv[0])
        if FAILS.get(point) == (argv[0], seen.count(argv[0])):
            raise subprocess.CalledProcessError(1, argv, "", "it failed")
        return docker(*argv, text=text)

    def stop(*_args, **_kwargs):
        failed = subprocess.CalledProcessError(1, ["docker", "run"], "", "no space")
        raise KeyboardInterrupt if point == "interrupt" else failed

    monkeypatch.setattr(template, "docker", failing)
    monkeypatch.setattr(template, "export" if point == "export" else "add_rootfs", stop)
    assert main(["template", "build", "dev"]) == 1
    assert docker.tags == before
    assert not [p for p in box.at(DATA).iterdir() if p.name.startswith(".export-")]


@pytest.mark.parametrize("name", ["agent", "tools", ""])
def test_no_export_tools_or_agent_or_unmatched_ones_build_nothing(host, name, capsys):
    folder, docker, box, _, exports = host
    manifest = json.loads((folder / "manifest.json").read_text())
    if name:
        with (folder / manifest["vm"][name]["file"]).open("ab") as file:
            file.write(b"\0" * 512)
    else:
        del manifest["vm"]
        (folder / "manifest.json").write_text(json.dumps(manifest))
    assert main(["template", "build", "dev"]) == 1
    err = capsys.readouterr().err
    assert ("does not match the release manifest" if name else "HOSTBOX_AGENT") in err
    assert not [call for call in docker.calls if call[0] == "build"]
    assert not exports and not listed(box)


def test_the_release_carries_the_export_tools_and_the_agent():
    script = (REPO / "scripts/release.sh").read_text()
    assert "$(entry agent templates/hostbox-agent)" in script
    assert "$(entry tools templates/source/export.tar)" in script


def test_an_interrupted_export_leaves_no_container_running(monkeypatch, tmp_path):
    ran = []

    def run(argv, **_kwargs):
        ran.append(argv)
        if argv[1] == "run":
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, 0, "c1\n", "")

    monkeypatch.setattr(template.subprocess, "run", run)
    tree = nullcontext(subprocess.CompletedProcess([], 0))
    monkeypatch.setattr(template.subprocess, "Popen", lambda *_a, **_k: tree)
    monkeypatch.setattr(template, "volume_name", lambda ref: "hostbox:1024")
    monkeypatch.setattr(template, "stamp", lambda ref: ("0", str(uuid.UUID(int=0))))
    monkeypatch.setattr(template, "image_env", lambda ref: b"[]")
    monkeypatch.setattr(template, "image_hosts", lambda ref: b"")
    monkeypatch.setattr(template, "image_volumes", lambda ref: [])
    with pytest.raises(KeyboardInterrupt):
        template.export("dev", tmp_path / "agent", tmp_path / "root", "tools", "ref")
    [name] = [argv[argv.index("--name") + 1] for argv in ran if argv[1] == "run"]
    assert ["docker", "rm", "-f", name] in ran


KEPT = "hostbox-candidate-dev:kept", "hostbox-export-tools:kept"


def test_an_unchanged_rebuild_on_the_legacy_builder_is_no_new_version(
    host, monkeypatch
):
    """The legacy builder's cache is the step images under an image the engine
    keeps: with none kept, every step runs again and gives a new image and root."""
    _, docker, box, _, _ = host
    cache, fresh, changed = {}, (f"sha256:{n:064x}" for n in range(1, 99)), []

    def legacy(*argv, text=True, step=None):
        if argv[:4] == ("image", "inspect", "--format", "{{len .RepoTags}}"):
            tags = sum(image == argv[4] for image in docker.tags.values())
            return subprocess.CompletedProcess(argv, 0, f"{tags}\n", "")
        said = docker(*argv, text=text)
        if argv[0] == "build":
            natural = docker.tags[tag := argv[argv.index("-t") + 1]]
            if changed or cache.get(natural) not in docker.tags.values():
                cache[natural] = next(fresh)
            docker.tags[tag] = cache[natural]
        return said

    def export(template_id, agent, output, helper, ref, run):
        said = b"hostbox:1024".ljust(16, b"\0")
        output.write_bytes(bytes(1144) + said + docker.tags[ref].encode())

    monkeypatch.setattr(template, "docker", legacy)
    monkeypatch.setattr(template, "export", export)
    for _ in range(2):
        assert main(["template", "build", "dev"]) == 0
    assert len(listed(box)) == 1
    first = [docker.tags[tag] for tag in KEPT]
    built = json.loads((box.at(DATA) / "built.json").read_text())
    assert [built[tag] for tag in KEPT] == [{"gave": i, "before": ""} for i in first]
    changed.append(True)
    docker.tags["owner:backup"] = first[1]  # by id, the engine would take this tag
    assert main(["template", "build", "dev"]) == 0
    assert len(listed(box)) == 2  # beside the old, and the old images go
    assert [docker.tags[tag] for tag in KEPT] != first
    assert ("rmi", first[0]) in docker.calls
    assert ("rmi", first[1]) not in docker.calls and "owner:backup" in docker.tags


def test_a_build_has_hostboxd_remove_older_roots(host, monkeypatch, capsys):
    gone = [{"id": "dev", "version": "0123456789ab", "bytes": 2**31}]
    monkeypatch.setitem(HOSTBOXD, "answer", {"removed": {"templates": gone}})
    assert main(["template", "build", "dev"]) == 0
    asked = {"disks": False, "snapshots": False, "templates": ["dev"]}
    assert HOSTBOXD["sent"] == [(f"{URL}/v1/admin/gc", "Bearer hbo_owner", asked)]
    err = capsys.readouterr().err
    assert "removed template dev 0123456789ab (2048 MiB)" in err
    assert "gave back 2.00 GiB" in err


def test_with_hostboxd_down_a_build_removes_no_root_and_says_what_will(host, capsys):
    box = host[2]
    assert main(["template", "build", "dev"]) == 0
    assert main(["template", "build", "dev"]) == 0
    err = capsys.readouterr().err
    assert "Removed no older root of dev, since cannot reach hostboxd" in err
    assert "hostbox admin gc --templates" in err and "--templates --yes" not in err
    assert len(listed(box)) == 2
    assert {url for url, *_ in HOSTBOXD["sent"]} == {f"{URL}/v1/admin/gc"}


def test_an_export_takes_its_time_and_ids_from_the_image(monkeypatch):
    image = "sha256:540c97dad33b8c3a6dd14a56f065f241" + "0" * 32
    for created in ("2026-11-22T21:30:42.123456789Z", "2026-11-22T13:30:42.5-08:00"):
        said = f"{created} {image}\n"
        monkeypatch.setattr(
            template, "docker", lambda *a, s=said: subprocess.CompletedProcess(a, 0, s)
        )
        assert template.stamp("ref") == (
            "1795383042", "540c97da-d33b-8c3a-6dd1-4a56f065f241"
        )  # fmt: skip


def test_an_owners_file_names_the_releases_base_through_the_argument(host, tmp_path):
    """The file and its folder go to the engine as they are: nothing is copied."""
    _, docker, _, loaded, exports = host
    file = owners(tmp_path, "named")
    (file.parent / ".dockerignore").write_text("private-key\n")
    there = sorted(file.parent.iterdir())
    assert main(["template", "build", "mine", "--dockerfile", str(file)]) == 0
    assert loaded == ["base"] and exports == ["mine"]
    assert building(docker) == (file.resolve(), file.parent.resolve(), RELEASES)
    assert docker.resolved[0] == ["hostbox-template-base:aaaaaaaaaaaa"]
    assert docker.tags["hostbox-template-base:latest"] == MOVED
    assert file.read_bytes() == OWNERS["named"].encode()
    assert sorted(file.parent.iterdir()) == there


@pytest.mark.parametrize("before", [None, MOVED])
def test_loading_base_never_moves_latest_so_no_kill_can_leave_it_moved(
    host, before, monkeypatch
):
    _, docker, *_ = host
    latest, during = "hostbox-template-base:latest", []
    docker.tags.pop(latest)
    docker.tags |= {latest: before} if before else {}
    load = template.add_named_template

    def seen(*args, **kwargs):
        load(*args, **kwargs)
        during.append(docker.tags.get(latest))

    monkeypatch.setattr(template, "add_named_template", seen)
    assert main(["template", "build", "dev"]) == 0
    assert during == [before] and docker.tags.get(latest) == before
    assert not [call for call in docker.calls if latest in call]


def test_a_bare_from_on_firecracker_says_what_to_write(host, tmp_path, capsys):
    _, docker, _, _, exports = host
    del docker.tags["hostbox-template-base:latest"]
    file = owners(tmp_path, "bare")
    assert main(["template", "build", "mine", "--dockerfile", str(file)]) == 1
    err = capsys.readouterr().err
    assert "pull access denied for hostbox-template-base" in err
    assert "ARG HOSTBOX_BASE=hostbox-template-base\n  FROM $HOSTBOX_BASE" in err
    assert file.read_bytes() == OWNERS["bare"].encode() and exports == []


def test_a_build_on_firecracker_keeps_the_roots_hosts_beside_it(host, monkeypatch):
    folder, docker, box, loaded, exports = host
    exported = template.export

    def export(template_id, agent, output, *args, **kwargs):
        exported(template_id, agent, output, *args, **kwargs)
        output.with_suffix(".hosts").write_text('["pypi.org"]')

    monkeypatch.setattr(template, "export", export)
    assert main(["template", "build", "dev"]) == 0
    [found] = listed(box)
    assert found.egress_hosts == ("pypi.org",)
    beside = box.at(f"{TEMPLATES}/dev-{found.digest.removeprefix('sha256:')}.hosts")
    assert beside.stat().st_mode & 0o777 == 0o644


TRIXIE = "sha256:" + "d" * 64  # the id of the export tools' base, once pulled
TOOLS = (REPO / "templates/export/Dockerfile").read_text()
TOOLS_BASE = re.match(r"FROM (\S+)\n", TOOLS)[1]


def pulling(docker, owner_pulls=False, fails=0):
    """An engine whose build of the export tools pulls their base when it lacks it,
    and fails the first `fails` times after that pull; with `owner_pulls`, the owner
    pulls that base just after the engine lists its images for that build, which
    follows the template's own."""

    def engine(*argv, text=True, step=None):
        if argv[:2] == ("images", "-a"):  # every id, as the engine lists them
            ids = "".join(f"{image}\n" for image in {*docker.tags.values()})
            if owner_pulls and any(call[0] == "build" for call in docker.calls):
                docker.tags[TOOLS_BASE] = TRIXIE
            return subprocess.CompletedProcess(argv, 0, ids, "")
        if argv == ("pull", "--quiet", TOOLS_BASE):
            docker.tags[TOOLS_BASE] = TRIXIE  # as a pull by digest names it
        if argv[0] == "build" and "export/Dockerfile" in argv[argv.index("-f") + 1]:
            docker.tags.setdefault(TOOLS_BASE, TRIXIE)
            if engine.fails:
                engine.fails -= 1
                said = "E: Unable to locate package e2fsprogs"
                raise subprocess.CalledProcessError(100, ("docker", *argv), "", said)
        return docker(*argv, text=text, step=step)

    engine.fails = fails
    return engine


def recorded(box):
    return json.loads((box.at(DATA) / "images.json").read_text())


@pytest.mark.parametrize("before", [False, True])
def test_the_export_tools_base_is_recorded_as_pulled_only_where_the_build_pulled_it(
    host, monkeypatch, before
):
    """The export tools are hostbox's own image on a pinned base, as the proxy is: a
    base hostbox pulled for them goes with a purge, and one the engine held before
    stays."""
    _, docker, box, _, _ = host
    if before:
        docker.tags["debian:trixie-slim"] = TRIXIE  # the owner's, by another reference
    monkeypatch.setattr(template, "docker", pulling(docker))
    for _ in range(2):  # a rebuild pulls nothing, and records it once
        assert main(["template", "build", "desktop"]) == 0
    record = recorded(box)
    if before:
        assert TRIXIE not in record["images"] and not record.get("pulled")
    else:
        assert record["pulled"] == [TRIXIE] and record["images"].count(TRIXIE) == 1
        assert record["images"][0] == TRIXIE  # removed last, after what it is under
        assert TRIXIE not in record.get("made", [])


def test_a_base_the_owner_pulls_while_hostbox_lists_is_not_taken(host, monkeypatch):
    """The owner pulls the pinned base after the engine's listing and before the
    build: hostbox finds it there, pulls nothing, and so claims nothing."""
    _, docker, box, _, _ = host
    engine = pulling(docker, owner_pulls=True)
    monkeypatch.setattr(template, "docker", engine)
    assert main(["template", "build", "desktop"]) == 0
    assert TRIXIE not in recorded(box)["images"] and not recorded(box).get("pulled")


def test_a_base_pulled_for_a_build_that_fails_is_recorded(host, monkeypatch):
    """The pull is recorded as it ends, before the build: a build that fails after
    it leaves the record, which the retry, finding the base held, keeps."""
    _, docker, box, _, _ = host
    monkeypatch.setattr(template, "docker", pulling(docker, fails=1))
    assert main(["template", "build", "desktop"]) != 0
    assert recorded(box)["pulled"] == [TRIXIE]
    assert main(["template", "build", "desktop"]) == 0
    record = recorded(box)
    assert record["pulled"] == [TRIXIE] and record["images"][0] == TRIXIE
