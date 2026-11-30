import os
import re
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS
from test_install_sh import STUB_TAR, sha256, without_the_preflight

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host

POOL = replace(FACTS, quota_mount=False, data_mounted=False)
NAMES = ("hostbox", "hostbox-pool.img")


def du(path: Path) -> int:
    return int(subprocess.check_output(["du", "-sm", str(path)]).split()[0])


@pytest.mark.parametrize("facts", [POOL, FACTS], ids=["pool", "no pool"])
def test_a_plain_uninstall_says_what_du_says_of_what_it_kept(
    box, machine, release, monkeypatch, capsys, facts
):
    host.install(box, release, facts)
    data, image = (machine.root / "var/lib" / name for name in NAMES)
    (data / "disks/m1").mkdir(parents=True, exist_ok=True)
    (data / "disks/m1/f").write_bytes(os.urandom(5 * 2**19))
    os.link(data / "disks/m1/f", data / "disks/m1/linked")
    with open(data / "disks/m1/sparse", "wb") as sparse:
        sparse.truncate(100 * 2**20)
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    monkeypatch.setattr(cli, "answers", lambda _: False)
    assert main(["host", "uninstall"]) == 0
    said = re.findall(r"^Kept (.+): (\d+) MiB\.$", capsys.readouterr().out, re.M)
    kept = [data, machine.root / "etc/hostbox", *[image] * (facts is POOL)]
    assert said == [(str(path), str(du(path))) for path in kept]
    assert said[0][1] == "3"


def test_install_sh_keeps_uvs_cache_in_its_own_folder_and_removes_it(tmp_path):
    tarball = tmp_path / "hostbox-1.0.0-linux-amd64.tar.gz"
    tarball.write_bytes(b"release")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{sha256(b'release')}  {tarball.name}\n")
    (tmp_path / "bin").mkdir()
    calls = tmp_path / "uv-calls"
    uv = f'printf \'#!/bin/sh\\necho "$@" >>"{calls}"\\n\' >"$2/uv"'
    stub = STUB_TAR.replace("printf '#!/bin/sh\\n' >\"$2/uv\"", uv)
    (tmp_path / "bin/tar").write_text(stub % (tmp_path / "handed"))
    (tmp_path / "bin/tar").chmod(0o755)
    given = {"SHA256": sha256(sums.read_bytes()), "tarball": tarball, "sums": sums,
             "platform": "Linux"}  # fmt: skip
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    done = subprocess.run(["sh", "-c", without_the_preflight(**given)], env=env)
    assert done.returncode == 0
    made = [line.split() for line in calls.read_text().splitlines()]
    assert [argv[:2] for argv in made] == [["venv", "--quiet"], ["pip", "install"]]
    caches = {Path(argv[argv.index("--cache-dir") + 1]) for argv in made}
    assert len(caches) == 1 and caches.pop().parent == Path(made[0][-1]).parent
    assert not Path(made[0][-1]).parent.exists()


def test_an_unpack_keeps_uvs_cache_in_the_runs_folder_and_removes_it(
    box, machine, release
):
    host.install(box, release, FACTS)
    made = [argv for argv in machine.calls if argv[0].endswith("/uv")]
    assert [argv[1] for argv in made] == ["venv", "pip"]
    caches = {Path(argv[argv.index("--cache-dir") + 1]) for argv in made}
    assert len(caches) == 1
    cache = caches.pop()
    assert cache.parent == release.folder.parent and not cache.exists()
