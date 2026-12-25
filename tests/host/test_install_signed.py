import os
import shutil
from pathlib import Path

import pytest
from install_fakes import FACTS, tree
from test_signed import keypair, sign, signers_for
from test_upgrade import packed

from hostbox.cli.main import main
from hostbox.host import signed
from hostbox.host.own import HOST_SIGNERS


@pytest.fixture
def cli(monkeypatch, box):
    monkeypatch.setattr("hostbox.cli.host.target", lambda: box)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: FACTS)
    tested = []
    monkeypatch.setattr(
        "hostbox.cli.host.self_test", lambda client, **_: tested.append(client)
    )
    monkeypatch.setattr("hostbox.cli.host.owner", lambda _: "owner")
    monkeypatch.setattr("hostbox.cli.host.address", lambda: "203.0.113.7")
    return tested


def test_a_tarball_that_matches_sha256_installs(box, machine, release, cli):
    tarball, digest = packed(release)
    assert main(["host", "install", "--from", str(tarball), "--sha256", digest]) == 0
    assert (machine.root / "opt/hostbox/0.1.0").is_dir()
    assert cli == ["owner"]


@pytest.mark.parametrize("given", [[], ["--sha256", "0" * 64]])
def test_an_unverified_install_changes_nothing_and_says_why(
    box, machine, release, cli, capsys, given
):
    tarball, _ = packed(release)
    before, machine.calls = tree(machine.root), []
    assert main(["host", "install", "--from", str(tarball), *given]) == 1
    assert ("no release key" if not given else "--sha256") in capsys.readouterr().err
    assert tree(machine.root) == before
    assert machine.calls == [] and cli == []


def test_an_unpacked_release_is_refused_before_any_change(
    box, machine, release, cli, capsys
):
    before, machine.calls = tree(machine.root), []
    assert main(["host", "install", "--from", str(release.folder)]) == 1
    assert "tarball" in capsys.readouterr().err
    assert tree(machine.root) == before and machine.calls == []


@pytest.mark.install
def test_a_release_signed_by_a_key_in_the_host_file_installs(
    box, machine, release, cli, monkeypatch, tmp_path
):
    monkeypatch.setattr(signed, "OWNER", os.getuid())
    key = keypair(tmp_path)
    box.at(HOST_SIGNERS).parent.mkdir(parents=True, exist_ok=True)
    Path(shutil.copy(signers_for(tmp_path, key), box.at(HOST_SIGNERS))).chmod(0o644)
    tarball, digest = packed(release)
    sums = tarball.with_name("SHA256SUMS")
    sums.write_text(f"{digest}  {tarball.name}\n")
    sign(key, sums)
    assert main(["host", "install", "--from", str(tarball)]) == 0
    assert (machine.root / "opt/hostbox/0.1.0").is_dir()
    sums.write_text(f"{digest}  {tarball.name}\n{'0' * 64}  other\n")
    assert main(["host", "install", "--from", str(tarball)]) == 1
