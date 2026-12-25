"""A build killed at any Docker call leaves a record, and the next build removes
what it names, and no tag, container, folder, or record that is not the dead run's."""

import fcntl
import json
from pathlib import Path

import pytest
from test_template_build import GOOD, FakeDocker, dockerfile  # noqa: F401
from test_template_firecracker import host, release  # noqa: F401

from hostbox.cli import template
from hostbox.cli.main import main

PLANTED = "hostbox-candidate-dev:" + "f" * 32


class Killed(BaseException):
    """SIGKILL: no call after it reaches Docker, and so no cleanup does."""


def killing(docker, at, data):  # from the record on: calls before it only read
    seen = []

    def call(*argv, text=True, step=None):
        seen.extend([argv] * any(data.glob("builds/*.json")))
        if len(seen) > at:
            raise Killed
        return docker(*argv, text=text)

    return call


def dead_then_rerun(monkeypatch, docker, data, argv, at):
    docker.tags[PLANTED] = "sha256:" + "e" * 64
    docker("create", "--name", "planted", "--label", "hostbox.template=base", PLANTED)
    monkeypatch.setattr(template, "docker", killing(docker, at, data))
    with pytest.raises(Killed):
        main(argv)
    [run] = [record.stem for record in (data / "builds").glob("*.json")]
    (data / f".export-{run}abc").mkdir(exist_ok=True)  # as a kill leaves it
    monkeypatch.setattr(template, "docker", docker)
    assert main(argv) == 0
    assert not list((data / "builds").iterdir())
    assert not [p for p in data.iterdir() if p.name.startswith(".export-")]
    assert not [name for name in [*docker.tags, *docker.containers] if run in name]
    assert docker.tags[PLANTED] and "planted" in docker.containers


@pytest.mark.parametrize("at", range(10))  # each call of the build, in order
def test_a_killed_docker_build_is_cleaned_by_the_next(
    dockerfile, monkeypatch, tmp_path, capsys, at  # noqa: F811
):
    argv = ["template", "build", "shop", "--dockerfile", str(dockerfile)]
    dead_then_rerun(monkeypatch, FakeDocker(GOOD), tmp_path / "data", argv, at)


@pytest.mark.parametrize("at", range(13))
def test_a_killed_firecracker_build_is_cleaned_by_the_next(
    host, monkeypatch, capsys, at  # noqa: F811
):
    _, docker, box, _, _ = host
    fake = template.export

    def export(template_id, agent, output, helper, ref, run):
        for what in ("source", "export"):
            template.docker("create", "--name", f"hostbox-{what}-{run}", ref)
        fake(template_id, agent, output, helper, ref)

    monkeypatch.setattr(template, "export", export)
    data, argv = box.at("/var/lib/hostbox"), ["template", "build", "dev"]
    dead_then_rerun(monkeypatch, docker, data, argv, at)


@pytest.mark.parametrize("vm", [False, True])
def test_a_killed_installs_build_unpacked_its_sources_where_the_next_removes_them(
    request, monkeypatch, tmp_path, vm
):
    """Not in /tmp, which no build or purge reads: in a folder its record names."""
    docker = request.getfixturevalue("host" if vm else "release")[1]
    data, contexts = tmp_path / ("root/var/lib/hostbox" if vm else "data"), []

    def build(*argv, text=True, step=None):
        if argv[0] == "build" or contexts:
            contexts.append(Path(argv[-1]))
            raise Killed
        return docker(*argv, text=text)

    monkeypatch.setattr(template, "docker", build)
    with pytest.raises(Killed):
        main(["template", "build", "dev"])
    [run] = [record.stem for record in (data / "builds").glob("*.json")]
    assert contexts[0].parent.parent == data
    assert contexts[0].parent.name.startswith(f".export-{run}")


def test_a_build_that_still_runs_is_left_alone(dockerfile, monkeypatch, tmp_path):  # noqa: F811
    docker, run = FakeDocker(GOOD), "1" * 32
    docker.tags[tag := f"hostbox-candidate-shop:{run}"] = "sha256:" + "e" * 64
    monkeypatch.setattr(template, "docker", docker)
    (record := tmp_path / f"data/builds/{run}.json").parent.mkdir(parents=True)
    record.write_text(json.dumps({"tags": [tag], "containers": []}))
    with record.open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)  # as the running build holds it
        assert main(["template", "build", "shop", "--dockerfile", str(dockerfile)]) == 0
    assert record.exists() and tag in docker.tags
    built = [argv[:2] for argv in docker.calls]
    assert ("build", "--force-rm") in built  # no intermediate container is left


def test_an_installs_build_records_the_tags_it_gives(release, tmp_path, capsys):  # noqa: F811
    _, docker = release
    docker.tags["hostbox-template-dev:latest"] = before = "sha256:" + "d" * 64
    assert main(["template", "build", "dev"]) == 0
    digest = capsys.readouterr().out.strip()
    assert json.loads((tmp_path / "data/built.json").read_text()) == {
        "hostbox-template-dev:latest": {"gave": digest, "before": before},
        f"hostbox-template-dev:{digest[7:19]}": {"gave": digest, "before": ""},
    }


def test_a_run_whose_cleanup_failed_keeps_its_record_for_the_next_sweep(tmp_path):
    from hostbox.host import builds

    answers = {"rmi": False}

    def gone(*argv):
        return answers.get(argv[0], True)

    with builds.recorded(tmp_path, "dev", gone) as run:
        pass
    assert [path.stem for path in (tmp_path / "builds").iterdir()] == [run]
    answers["rmi"] = True
    assert builds.sweep(tmp_path, gone) == []
    assert list((tmp_path / "builds").iterdir()) == []


MALFORMED = [("built.json", '{"egress:o": 1}'), ("images.json", '{"before": []}')]


@pytest.mark.parametrize(("name", "text"), MALFORMED)
def test_an_installs_build_goes_on_past_a_record_it_cannot_read(
    release, tmp_path, caplog, name, text  # noqa: F811
):
    """The record stays as it was, and one line says the build is not recorded."""
    _, docker = release
    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "data" / name).write_text(text)
    assert main(["template", "build", "dev"]) == 0
    assert "hostbox-template-dev:latest" in docker.tags
    assert (tmp_path / "data" / name).read_text() == text
    said = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(said) == 1 and str(tmp_path / "data" / name) in said[0]
