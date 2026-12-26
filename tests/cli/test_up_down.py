import asyncio
import json
import os
import stat
import subprocess
import sys
from argparse import Namespace
from contextlib import closing
from dataclasses import replace
from time import monotonic, sleep

import pytest
from cli_rig import CLOSED, Rig, unsleeping
from test_store import machine

from hostbox.cli.main import main
from hostbox.cli.service import status
from hostbox.daemon import FAKE_TEMPLATE, NOT_YET, CannotStart, made_by, owner_token, up
from hostbox.dirs import NAMES, Dirs
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.host.units import REFUSED
from hostbox.lock import hold, holder
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def gone(pid):
    deadline = monotonic() + 5
    while alive(pid) and monotonic() < deadline:
        sleep(0.05)
    return not alive(pid)


def detach(rig):
    started = subprocess.run(
        rig.launch("up", "--runtime", "fake", "--detach", "--json"), env=rig.env(),
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert started.returncode == 0, started.stderr
    answer = json.loads(started.stdout)
    rig.url = answer["url"]
    return answer["pid"]


@pytest.fixture
def rig(tmp_path):
    rig = Rig(tmp_path)
    yield rig
    if (pid := holder(tmp_path / ".hostbox/hostboxd.pid")) is not None:
        os.kill(pid, 15)


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


def failing(*_, **__):
    raise AssertionError("hostboxd started")


def test_up_closes_an_open_data_directory(tmp_path):
    (tmp_path / ".hostbox").mkdir(mode=0o755)
    (tmp_path / ".hostbox").chmod(0o755)
    rig = Rig(tmp_path).up()
    rig.stop()
    assert mode_of(tmp_path / ".hostbox") == 0o700


def test_up_refuses_a_data_directory_it_does_not_own(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOSTBOX_PORT", "0")
    monkeypatch.setattr("hostbox.daemon.uvicorn.Server.run", failing)
    monkeypatch.setattr("os.getuid", lambda: os.geteuid() + 1)
    (tmp_path / ".hostbox").mkdir(mode=0o755)
    (tmp_path / ".hostbox").chmod(0o755)
    with pytest.raises(CannotStart, match="does not own"):
        up("fake")
    assert mode_of(tmp_path / ".hostbox") & 0o777 != 0o700


def stored(data, *ids):
    data.mkdir(mode=0o700, exist_ok=True)
    with closing(Store(data / "hostbox.sqlite3")) as store, store.transaction() as tx:
        for id in ids:
            tx.insert_machine(machine(id))
        return data / "installs" / store.meta.install_id / "disks"


def rows(data):
    with closing(Store(data / "hostbox.sqlite3")) as store, store.transaction() as tx:
        return tx.machines_at_work()


def test_up_refuses_a_runtime_beside_firecracker_disks(tmp_path):
    data = tmp_path / ".hostbox"
    disks = stored(data, "m_1", "m_2")
    disks.mkdir(parents=True)
    (disks / "m_1.ext4").write_bytes(b"")
    before, rig = rows(data), Rig(tmp_path)
    said = subprocess.run(
        rig.launch("up", "--runtime", "fake"), env=rig.env(), capture_output=True,
        text=True, timeout=30,
    )  # fmt: skip
    assert said.returncode == REFUSED
    assert said.stderr.splitlines() == [
        f"hostbox: cannot start the fake runtime: Firecracker keeps the disks of "
        f"1 machine here in {disks}; run hostbox up --runtime firecracker"
    ]  # fmt: skip
    assert rows(data) == before


def test_firecracker_refuses_machines_it_never_kept_a_disk_for(install, monkeypatch):
    monkeypatch.setattr("hostbox.daemon.uvicorn.Server.run", failing)
    (install.config / "token").write_text(f"hbo_{'a' * 43}")
    config = install.config / "config.toml"
    config.write_text('runtime = "firecracker"\n')
    disks = stored(install.data, "m_1")
    with pytest.raises(CannotStart) as refused:
        up()
    assert str(refused.value) == (
        "cannot start the firecracker runtime: the database has 1 machine, names no "
        f"runtime, and {disks}, where Firecracker keeps their disks, does not exist; "
        "put that folder back, or if their disks are gone run hostbox host made-by "
        f'firecracker, or if Docker made them set runtime = "docker" in {config}'
    )  # fmt: skip
    assert not disks.exists()
    # The owner's word is the way out: the same start then passes this check.
    assert main(["host", "made-by", "firecracker"]) == 0
    made_by("firecracker", install.data, "{}")


def record(data, kind):
    with closing(Store(data / "hostbox.sqlite3")) as store:
        store.record_runtime(kind)


def recorded(data):
    with closing(Store(data / "hostbox.sqlite3")) as store:
        return store.meta.runtime


def standing_in(monkeypatch, *disks):
    """The configured runtime, as a fake that lists these disks."""

    def started(kind, config, install_id, *_, **__):
        runtime = FakeRuntime(
            Capabilities(True, False, False, False, 0), install_id, None,
            (FAKE_TEMPLATE,), recording=False,
        )  # fmt: skip
        for id in disks:
            asyncio.run(runtime.ensure_disk(id, 1, None))
        return runtime, {}

    monkeypatch.setattr("hostbox.daemon.started_runtime", started)
    served = []
    monkeypatch.setattr(
        "hostbox.daemon.uvicorn.Server.run", lambda *_, **__: served.append(True)
    )
    return served


def configured(install, runtime):
    (install.config / "token").write_text(f"hbo_{'a' * 43}")
    config = install.config / "config.toml"
    config.write_text(f'runtime = "{runtime}"\n')
    return config


def test_a_runtime_that_did_not_make_the_machines_marks_nothing(tmp_path):
    data = tmp_path / ".hostbox"
    stored(data, "m_1", "m_2")
    record(data, "docker")
    before, rig = rows(data), Rig(tmp_path)
    said = subprocess.run(
        rig.launch("up", "--runtime", "fake"), env=rig.env(), capture_output=True,
        text=True, timeout=15,
    )  # fmt: skip
    assert said.returncode == REFUSED
    assert said.stderr.splitlines() == [
        "hostbox: cannot start the fake runtime: docker made the 2 machines in "
        "this database; run hostbox up --runtime docker"
    ]
    assert rows(data) == before and recorded(data) == "docker"


def test_an_old_database_takes_the_runtime_that_lists_its_disks(install, monkeypatch):
    configured(install, "docker")
    stored(install.data, "m_1", "m_2")
    assert recorded(install.data) is None
    served = standing_in(monkeypatch, "m_2")
    up()
    assert served == [True] and recorded(install.data) == "docker"


def test_an_old_database_refuses_a_runtime_that_finds_none_of_its_disks(
    install, monkeypatch
):
    config = configured(install, "firecracker")
    stored(install.data, "m_1").mkdir(parents=True)
    before, served = rows(install.data), standing_in(monkeypatch)
    with pytest.raises(CannotStart) as refused:
        up()
    assert str(refused.value) == (
        "cannot start the firecracker runtime: the database has 1 machine, names no "
        "runtime, and firecracker lists none of their disks; if firecracker made "
        "them and their disks are gone, run hostbox host made-by firecracker; if "
        f'docker made them, set runtime = "docker" in {config}'
    )
    assert served == [] and recorded(install.data) is None
    assert rows(install.data) == before


def test_no_firecracker_folder_is_no_evidence_for_docker(install, monkeypatch):
    config = configured(install, "docker")
    disks = stored(install.data, "m_1")
    before, served = rows(install.data), standing_in(monkeypatch)
    with pytest.raises(CannotStart) as refused:
        up()
    assert str(refused.value) == (
        "cannot start the docker runtime: the database has 1 machine, names no "
        "runtime, and docker lists none of their disks; if docker made them and "
        "their disks are gone, run hostbox host made-by docker; if firecracker made "
        f'them, set runtime = "firecracker" in {config}'
    )
    assert served == [] and recorded(install.data) is None
    assert rows(install.data) == before and not disks.exists()


def test_the_owner_says_which_runtime_made_the_machines(install, monkeypatch, capsys):
    configured(install, "docker")
    stored(install.data, "m_1")
    served = standing_in(monkeypatch)
    assert main(["host", "made-by", "docker"]) == 0
    assert recorded(install.data) == "docker"
    assert "docker made the machines" in capsys.readouterr().out
    up()
    assert served == [True] and recorded(install.data) == "docker"


def test_the_owner_cannot_say_another_runtime_than_the_record(install, capsys):
    stored(install.data, "m_1")
    record(install.data, "firecracker")
    assert main(["host", "made-by", "docker"]) == REFUSED
    assert capsys.readouterr().err == (
        "hostbox: the database already records that firecracker made its machines\n"
    )
    assert recorded(install.data) == "firecracker"


def test_made_by_needs_a_database(install, capsys):
    assert main(["host", "made-by", "docker"]) == 1
    database = install.data / "hostbox.sqlite3"
    assert capsys.readouterr().err == f"hostbox: there is no database at {database}\n"
    assert not database.exists()


def test_the_runtime_changes_once_no_machine_is_left(install, monkeypatch):
    configured(install, "firecracker")
    disks = stored(install.data)
    with closing(Store(install.data / "hostbox.sqlite3")) as store:
        with store.transaction() as tx:
            tx.insert_machine(replace(machine("m_1"), state=t.MachineState.DELETED))
    record(install.data, "docker")
    disks.mkdir(parents=True)
    served = standing_in(monkeypatch)
    up()
    assert served == [True] and recorded(install.data) == "firecracker"


def test_the_database_is_owner_only(tmp_path):
    rig = Rig(tmp_path).up()
    rig.stop()
    assert mode_of(tmp_path / ".hostbox/hostbox.sqlite3") == 0o600


@pytest.fixture
def install(tmp_path, monkeypatch):
    where = Dirs(tmp_path / "etc", tmp_path / "lib", tmp_path / "run")
    for name, path in zip(NAMES, (where.config, where.data, where.run), strict=True):
        path.mkdir()
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("HOSTBOX_PORT", "0")
    monkeypatch.setattr("hostbox.daemon.INSTALL", where)
    # In-process up() would leave the worker's root logger bound to a closed
    # capture stream. tests/api/test_logs.py exercises logging in a subprocess.
    monkeypatch.setattr("hostbox.daemon.logs", lambda level: None)
    return where


def test_an_install_without_a_token_does_not_start(install, monkeypatch):
    monkeypatch.setattr("hostbox.daemon.uvicorn.Server.run", failing)
    with pytest.raises(CannotStart, match="hostbox host install"):
        up("fake")
    assert not (install.config / "token").exists()


def test_an_install_leaves_its_read_only_config_directory_alone(install, monkeypatch):
    served = []
    monkeypatch.setattr(
        "hostbox.daemon.uvicorn.Server.run", lambda *_, **__: served.append(True)
    )
    (install.config / "token").write_text(f"hbo_{'a' * 43}")
    (install.config / "config.toml").write_text('runtime = "docker"\n')
    install.config.chmod(0o500)
    up("fake")
    assert served == [True]
    assert mode_of(install.config) == 0o500
    assert mode_of(install.data) == mode_of(install.run) == 0o700


def test_a_malformed_token_stops_hostboxd(tmp_path):
    (tmp_path / "token").write_text("short")
    with pytest.raises(CannotStart, match=str(tmp_path / "token")):
        owner_token(tmp_path / "token")


def test_metrics_says_when_there_are_no_samples(hostbox):
    assert hostbox("create", "--name", "a").returncode == 0
    said = hostbox("metrics", "a", "--since", "2h")
    assert said.returncode == 0 and "no samples" in said.stdout
    assert json.loads(hostbox("metrics", "a", "--json").stdout) == {"samples": []}


def test_detach_returns_and_down_stops_the_machines_and_hostboxd(rig):
    pid = detach(rig)
    assert alive(pid)
    assert rig("status").returncode == 0
    assert rig("create", "--name", "t").returncode == 0
    stopped = rig("down")
    assert stopped.returncode == 0, stopped.stderr
    assert gone(pid)
    assert rig("status").returncode == 75
    detach(rig)
    assert json.loads(rig("get", "t", "--json").stdout)["state"] == "stopped"


def test_down_refuses_a_url_that_is_not_this_hosts_hostboxd(rig):
    pid = detach(rig)
    assert rig("create", "--name", "t").returncode == 0
    refused = rig("down", HOSTBOX_URL=CLOSED)
    assert refused.returncode == 2
    assert "nothing stopped" in refused.stderr
    assert alive(pid)
    assert json.loads(rig("get", "t", "--json").stdout)["state"] == "running"
    assert rig("down").returncode == 0


def test_down_keep_leaves_the_machines_as_they_are(rig):
    pid = detach(rig)
    rig("create", "--name", "t")
    assert rig("down", "--keep").returncode == 0
    assert gone(pid)
    detach(rig)
    assert json.loads(rig("get", "t", "--json").stdout)["state"] == "running"


def test_a_second_up_is_refused_and_names_the_first(rig):
    pid = detach(rig)
    second = subprocess.run(
        rig.launch("up", "--runtime", "fake"), env=rig.env(),
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert second.returncode == NOT_YET
    assert f"already running (pid {pid})" in second.stderr
    assert rig("ls").returncode == 0


def test_down_with_nothing_running_is_done(rig):
    (rig.home / ".hostbox").mkdir()
    (rig.home / ".hostbox/hostboxd.pid").write_text(str(os.getpid()))
    done = rig("down")
    assert done.returncode == 0
    assert "not running" in done.stdout


def test_lock_tells_a_stale_file_from_a_live_holder(tmp_path):
    path = tmp_path / "pid"
    assert holder(path) is None
    held = hold(path)
    assert isinstance(held, int)
    assert hold(path) is None
    assert holder(path) == os.getpid()
    os.close(held)
    assert holder(path) is None


def test_status_says_what_is_up(hostbox):
    shown = hostbox("status")
    assert shown.returncode == 0
    for fact in ("up", hostbox.url, "fake", "0 of 4 slots", "The fake runtime"):
        assert fact in shown.stdout
    body = json.loads(hostbox("status", "--json").stdout)
    assert body["hostboxd"]["status"] == "ok"
    assert body["host"]["runtime"]["kind"] == "fake"
    assert body["pool"]["slots"]["held"] == 0


def test_status_says_when_hostboxd_is_down(hostbox):
    down = hostbox("status", HOSTBOX_URL=CLOSED)
    assert down.returncode == 75
    assert "cannot reach hostboxd" in down.stderr


def test_status_answers_at_once_when_hostboxd_is_down(tmp_path):
    said = unsleeping(Rig(tmp_path).env(), "status")
    assert said.returncode == 75 and "cannot reach hostboxd" in said.stderr, said.stderr


def test_pool_counts_slots_and_machines(hostbox):
    hostbox("create", "--name", "t", "--mem-mib", "256")
    hostbox("create", "--name", "s", "--stopped")
    body = json.loads(hostbox("pool", "--json").stdout)
    assert body["slots"] == {
        "held": 1, "maxInstances": 4, "memReservedMiB": 256, "memBudgetMiB": 2304,
        "vcpusReserved": 1, "vcpuBudget": 4,
    }  # fmt: skip
    assert body["machines"]["running"] == 1 and body["machines"]["stopped"] == 1
    assert body["queue"] == {"interactive": 0, "batch": 0, "oldestWaitSeconds": 0}
    assert body["draining"] is False
    said = hostbox("pool").stdout
    assert "1 of 4 slots" in said and "invariant violations: 0" in said


def test_the_cli_does_not_load_the_server():
    code = "import sys, hostbox.cli.main; sys.exit('fastapi' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code]).returncode == 0


def test_a_taken_port_is_named(hostbox, tmp_path):
    other = Rig(tmp_path / "other")
    other.home.mkdir()
    code = f"""
import hostbox.daemon as daemon
from hostbox.cli.main import main
daemon.PORT = {hostbox.url.rsplit(":", 1)[1]}
raise SystemExit(main(["up", "--runtime", "fake"]))
"""
    taken = subprocess.run(
        [sys.executable, "-c", code], env=other.env(),
        capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert taken.returncode == NOT_YET
    assert "cannot listen" in taken.stderr


def test_status_gives_the_wall_its_first_line(capsys):
    statement = "Isolation: shared kernel.\nEvery machine shares this host's kernel."
    slots = {"held": 0, "maxInstances": 1, "memReservedMiB": 0, "memBudgetMiB": 512}
    slots |= {"vcpusReserved": 0, "vcpuBudget": 8}
    host = {"hostname": "lima-hostbox", "arch": "arm64", "runtime": {"kind": "docker"}}
    pool = {"slots": slots, "queue": {"interactive": 0, "batch": 0}, "draining": False}
    there = Namespace(url="http://127.0.0.1:8817", healthz=lambda: {"version": "0.1.0"},
                      host=lambda: host | {"isolation": {"statement": statement}},
                      pool=lambda: pool)  # fmt: skip
    status(there, Namespace(json=False))
    assert "isolation:  shared kernel.\npool:" in capsys.readouterr().out


@pytest.mark.parametrize("torn", [None, b"", b"\0" * 64, b'runtime = "firec'])
def test_a_torn_config_is_one_line_that_names_the_installer(
    install, monkeypatch, capsys, torn
):
    monkeypatch.setattr("hostbox.daemon.uvicorn.Server.run", failing)
    (install.config / "token").write_text(f"hbo_{'a' * 43}")
    if torn is not None:
        (install.config / "config.toml").write_bytes(torn)
    assert main(["up"]) == REFUSED
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "Traceback" not in said
    assert str(install.config / "config.toml") in said
    assert "sudo hostbox host install --from RELEASE" in said


@pytest.mark.parametrize("torn", [b"", b"\0" * 47, b"hbo_abc", b"\xff\xfe"])
def test_a_torn_token_is_one_line_that_names_rotate_owner(
    install, monkeypatch, capsys, torn
):
    monkeypatch.setattr("hostbox.daemon.uvicorn.Server.run", failing)
    (install.config / "token").write_bytes(torn)
    assert main(["up", "--runtime", "fake"]) == REFUSED
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "Traceback" not in said
    assert str(install.config / "token") in said
    assert "sudo hostbox token rotate-owner" in said



def test_a_database_newer_than_this_release_is_a_refusal_in_one_line(tmp_path):
    with closing(Store(tmp_path / "hostbox.sqlite3")) as store:
        store._conn.execute("UPDATE meta SET schema_version = schema_version + 1")
    with pytest.raises(CannotStart) as refused:
        made_by("fake", tmp_path, "{}")
    said = str(refused.value)
    assert refused.value.code == REFUSED and "\n" not in said
    assert "newer than this release" in said and "--rollback" in said


def test_made_by_on_a_newer_database_is_the_same_refusal(install, capsys):
    with closing(Store(install.data / "hostbox.sqlite3")) as store:
        store._conn.execute("UPDATE meta SET schema_version = schema_version + 1")
    assert main(["host", "made-by", "docker"]) == REFUSED
    said = capsys.readouterr().err
    assert said.count("\n") == 1 and "newer than this release" in said


def test_with_no_host_saved_a_wrong_token_says_where_it_went_and_what_to_do(
    rig, monkeypatch
):
    detach(rig)
    url, unnamed = rig.url, {k: v for k, v in rig.env().items() if k != "HOSTBOX_URL"}
    assert rig("ls").returncode == 0
    monkeypatch.setattr(rig, "env", lambda **extra: unnamed | extra)
    assert rig("ls").returncode == 0  # Its own port, not 8817.
    (rig.home / ".hostbox/token").write_text("hbo_another\n")
    refused = rig("ls")
    assert refused.returncode == 3 and f"went to {url}" in refused.stderr
    assert "hostbox connect" in refused.stderr
