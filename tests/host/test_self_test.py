import asyncio
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import pytest
from install_fakes import FACTS, release_at
from test_exec_contract import listening
from test_upgrade import packed

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.host import install as host
from hostbox.runtime.base import DiskMissing, RuntimeUnavailable
from hostbox.runtime.fake import FakeRuntime
from hostbox.store import evidence
from hostbox.store.store import Store, _encode


@pytest.fixture
def setup(tmp_path, box, monkeypatch, request):
    store = Store(tmp_path / "api.sqlite3")
    runtime = FakeRuntime(
        Capabilities(True, False, True, False, 12),
        store.meta.install_id,
        templates=[
            Template(
                id="base",
                version="1",
                digest="sha256:b",
                desktop=False,
                min_mem_mib=256,
            )
        ],
    )
    settings = Host(
        budget=Budget(
            max_instances=getattr(request, "param", 1),
            mem_budget_mib=2048,
            vcpu_budget=2,
        ),
        disk_budget_gib=10,
    )
    with listening(partial(create_app, store, runtime, settings, "hbo_t")) as server:
        client = Client(server.url, "hbo_t")
        monkeypatch.setattr(cli, "target", lambda: box)
        monkeypatch.setattr(cli, "probe", lambda: FACTS)
        monkeypatch.setattr(cli, "owner", lambda _: client)
        monkeypatch.setattr(cli, "address", lambda: "203.0.113.7")
        monkeypatch.setattr(cli, "as_root", lambda: None)
        monkeypatch.setattr(cli, "READY_SECONDS", 1)
        yield client, runtime
        client.close()
    store.close()


def run(release, command="install"):
    tarball, digest = packed(release)
    return main(["host", command, "--from", str(tarball), "--sha256", digest])


def retain_execs(box, tmp_path):
    with closing(sqlite3.connect(box.at(host.DATABASE))) as db, db:
        db.execute("ATTACH DATABASE ? AS api", (str(tmp_path / "api.sqlite3"),))
        db.execute("INSERT OR REPLACE INTO execs SELECT * FROM api.execs")
        db.execute("INSERT OR REPLACE INTO machines SELECT * FROM api.machines")


@pytest.mark.parametrize("path", ["fresh", "rerun", "install-upgrade", "upgrade"])
@pytest.mark.parametrize(
    "full,setup",
    [
        ("disk", 1),
        ("slots", 1),
        ("memory", 4),
        ("overhead", 4),
        ("cpu", 4),
        ("older", 4),
    ],
    indirect=["setup"],
)
def test_full_pool_passes_and_removes_its_machine(
    setup, box, release, tmp_path, monkeypatch, capsys, path, full
):
    client, runtime = setup
    if path != "fresh":
        assert run(release) == 0
        capsys.readouterr()
    occupant = client.settle(
        client.create(
            {
                "persistentDiskGiB": 10 if full == "disk" else 1,
                "memMiB": {"memory": 2036, "overhead": 1520}.get(full, 512),
                "vcpus": 2 if full == "cpu" else 1,
                "desiredState": "stopped" if full == "disk" else "running",
            }
        )
    )
    occupants = [occupant["id"]]
    if full == "older":
        occupants.append(
            client.create({"memMiB": 2036, "persistentDiskGiB": 1})["machineId"]
        )
    if path == "rerun":
        with box.at(host.CONFIG).open("a") as file:
            file.write("# repair this generated file\n")
    elif path != "fresh":
        release = release_at(tmp_path / "next", "0.2.0")
        monkeypatch.setattr(cli, "version", lambda _: "0.2.0")
    assert (run(release, "upgrade" if path == "upgrade" else "install") == 0) == (
        path != "fresh"
    )
    lines = capsys.readouterr().out.splitlines()
    skipped = [line for line in lines if line.startswith("Self-test skipped:")]
    assert len(skipped) == (path != "fresh")
    if skipped:
        assert ("disk" if full == "disk" else "slot") in skipped[0]
    assert {m["id"] for m in client.machines()} == set(occupants)
    assert len(runtime._host.disks) == len(occupants)
    assert len(runtime._host.instances) == (full != "disk")
    assert len(client.operations(state="queued")) == (full == "older")


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize(
    "fault", [None, "disk", "exec", "exit", "timeout", "start_timeout"]
)
def test_empty_pool_proves_exec_and_cleans_up_even_on_failure(
    setup, box, release, capsys, monkeypatch, existing, fault
):
    client, runtime = setup
    create = client.create

    def named(body):
        made = create(body)
        machine = client.machine(made["machineId"])
        assert machine["name"].startswith("hostbox-self-test-")
        assert (
            datetime.fromisoformat(machine["deleteAt"])
            - datetime.fromisoformat(machine["createdAt"])
        ).total_seconds() == 300
        return made

    monkeypatch.setattr(client, "create", named)
    if existing:
        host.install(box, release, FACTS)
        with box.at(host.CONFIG).open("a") as file:
            file.write("# repair this generated file\n")
    if fault in ("disk", "start_timeout"):

        async def broken(*args):
            if fault == "disk":
                raise DiskMissing("cannot make the test disk")
            await asyncio.sleep(1.5)

        monkeypatch.setattr(runtime, "ensure_disk", broken)
    elif fault == "exit":
        monkeypatch.setattr(cli, "SELF_TEST", {"cmd": "cat /data/missing"})
    elif fault == "timeout":
        monkeypatch.setattr(cli, "SELF_TEST", {"cmd": "sleep 10", "timeoutSeconds": 1})
    elif fault:
        runtime.faults.fail_next.add(fault)
    assert (run(release) == 0) == (fault is None)
    output = capsys.readouterr()
    assert ("Self-test passed:" in output.out) == (fault is None)
    assert "Self-test skipped:" not in output.out
    if fault == "start_timeout":
        assert "did not start" in output.err
    assert not client.machines()
    assert not runtime._host.disks and not runtime._host.instances
    assert all(
        args["size_gib"] == 1 for name, args in runtime.calls if name == "ensure_disk"
    )


@pytest.mark.parametrize("guest_fails", [False, True])
def test_cleanup_timeout_fails_and_names_the_machine(
    setup, release, monkeypatch, capsys, guest_fails
):
    client, runtime = setup

    if guest_fails:
        monkeypatch.setattr(cli, "SELF_TEST", {"cmd": "cat /data/missing"})

    async def unavailable(*args):
        raise RuntimeUnavailable("disk removal unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(runtime, "remove_disk", unavailable)
        assert run(release) == 1
        output = capsys.readouterr()
        (machine,) = client.machines()
        assert f"check machine {machine['id']} on the host under test" in output.err
        assert ("the self-test failed:" in output.err) == guest_fails
        assert "Self-test passed:" not in output.out
        cli.self_test(client, existing=True)
        assert "1 of 1 slots are held" in capsys.readouterr().out
        leftovers = client.machines()
        assert [m["name"].startswith("hostbox-self-test-") for m in leftovers] == [True]
    for machine in leftovers:
        client.settle(client.delete(machine["id"], confirm=machine["id"]), seconds=10)
    assert not client.machines() and not runtime._host.disks


def test_admission_failure_on_an_empty_pool_fails(
    setup, box, release, monkeypatch, capsys
):
    client, runtime = setup
    host.install(box, release, FACTS)
    box.at(host.CONFIG).write_text(box.at(host.CONFIG).read_text() + "# repair\n")
    monkeypatch.setattr("hostbox.engine.converger.admit", lambda *args: [])
    assert run(release) == 1
    output = capsys.readouterr()
    assert "did not start" in output.err and "Self-test skipped:" not in output.out
    assert not client.machines() and not runtime._host.disks
    assert not client.operations(state="queued")


def test_work_ahead_that_nothing_admits_is_not_a_full_pool(
    setup, box, release, monkeypatch, capsys
):
    client, runtime = setup
    assert run(release) == 0
    capsys.readouterr()
    box.at(host.CONFIG).write_text(box.at(host.CONFIG).read_text() + "# repair\n")
    monkeypatch.setattr("hostbox.engine.converger.admit", lambda *args: [])
    ahead = client.create({"persistentDiskGiB": 1, "memMiB": 256})["machineId"]
    assert run(release) == 1
    output = capsys.readouterr()
    assert "nothing holds one" in output.err and "skipped" not in output.out
    assert [m["id"] for m in client.machines()] == [ahead]


def test_work_ahead_that_is_still_making_its_disk_is_a_full_pool(
    setup, box, release, monkeypatch, capsys
):
    client, runtime = setup
    assert run(release) == 0
    capsys.readouterr()
    box.at(host.CONFIG).write_text(box.at(host.CONFIG).read_text() + "# repair\n")
    made = runtime.ensure_disk

    async def slow(*args, **kwargs):
        await asyncio.sleep(3)
        return await made(*args, **kwargs)

    monkeypatch.setattr(runtime, "ensure_disk", slow)
    ahead = client.create({"persistentDiskGiB": 1, "memMiB": 256})
    assert run(release) == 0
    assert "work ahead is being made" in capsys.readouterr().out
    assert client.settle(ahead, seconds=10)["state"] == "running"
    assert len(client.machines()) == 1


@pytest.mark.parametrize("repair", [False, True])
def test_failed_first_install_retries_until_passed(
    setup, box, release, monkeypatch, capsys, repair
):
    client, _ = setup
    if repair:
        assert run(release) == 0
        box.at(host.CONFIG).write_text(box.at(host.CONFIG).read_text() + "# repair\n")
    good = cli.SELF_TEST
    monkeypatch.setattr(cli, "SELF_TEST", {"cmd": "cat /data/missing"})
    for _ in range(2):
        assert run(release) == 1
        assert "the self-test failed:" in capsys.readouterr().err
        assert not client.machines()
    monkeypatch.setattr(cli, "SELF_TEST", good)
    assert run(release) == 0
    assert "Self-test passed:" in capsys.readouterr().out
    assert run(release) == 0
    assert "Self-test" not in capsys.readouterr().out
    record = box.at(host.OPT) / release.version / "self-test"
    assert record.read_text() == "passed\n"
    host.uninstall(box, lambda: None, "test", purge=True, confirm="test")
    assert not record.exists()


@pytest.mark.parametrize(
    "record", [None, "pending\n", "broken", "unreadable", "passed\n"]
)
@pytest.mark.parametrize("full", ["slots", "disk"])
def test_half_install_cannot_skip_for_capacity(
    setup, box, release, capsys, monkeypatch, record, full
):
    client, _ = setup
    host.install(box, release, FACTS)
    target = box.at(host.OPT) / release.version / "self-test"
    target.unlink(missing_ok=True)
    if record is not None:
        target.write_text(record)
    if record == "unreadable":
        read = Path.read_bytes

        def unreadable(path, *args, **kwargs):
            if path == target:
                raise PermissionError("unreadable record")
            return read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_bytes", unreadable)
    client.settle(
        client.create(
            {
                "name": "hostbox-self-test-leftover",
                "persistentDiskGiB": 10 if full == "disk" else 1,
            }
        )
    )
    box.at(host.CONFIG).write_text(box.at(host.CONFIG).read_text() + "# repair\n")
    assert (run(release) == 0) == (record == "passed\n")
    output = capsys.readouterr()
    assert ("Self-test skipped:" in output.out) == (record == "passed\n")
    if record == "passed\n":
        assert target.read_text() == record
    else:
        room = "1 GiB of disk budget" if full == "disk" else "one slot"
        assert output.err.endswith(
            "\nhostbox: the self-test needs capacity; the install is in place; "
            f"free {room}, then run the same install command again\n"
        )
        assert "/" not in output.err and "--from" not in output.err


@pytest.mark.parametrize("full", ["slots", "disk"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("command", ["install", "upgrade", "interrupted", "reinstall"])
def test_upgrade_skip_does_not_prove_new_version(
    setup, box, release, tmp_path, monkeypatch, capsys, legacy, command, full
):
    client, _ = setup
    if legacy:
        host.install(box, release, FACTS)
        assert cli.self_test(client)
    else:
        assert run(release) == 0
    if legacy or command == "reinstall":
        retain_execs(box, tmp_path)
    body = {"persistentDiskGiB": 10 if full == "disk" else 1}
    occupant = client.settle(client.create(body))
    if full == "disk":
        client.settle(client.act(occupant["id"], "stop"))
    newer = release_at(tmp_path / "next", "0.2.0")
    if command == "reinstall":
        host.uninstall(box, lambda: None, "test")
        newer = release
    monkeypatch.setattr(cli, "version", lambda _: newer.version)
    if command == "interrupted":
        with monkeypatch.context() as fault:

            def broken(*args):
                raise cli.Failed("apply broke")

            fault.setattr(host, "apply", broken)
            assert run(newer, "upgrade") == 1
        assert host.installed_version(box) == newer.version
        assert host.unfinished(box)["from"] == release.version
    capsys.readouterr()
    releases = [newer, newer]
    if command in ("upgrade", "interrupted"):
        releases.append(release_at(tmp_path / "third", "0.3.0"))
    for index, newer in enumerate(releases):
        upgrade = index == 2 or (index == 0 and command == "upgrade")
        assert run(newer, "upgrade" if upgrade else "install") == 0
        assert "Self-test skipped:" in capsys.readouterr().out
        record = box.at(host.OPT) / newer.version / "self-test"
        assert record.read_text() == "pending\n"
    assert [m["id"] for m in client.machines()] == [occupant["id"]]
    client.settle(client.delete(occupant["id"], confirm=occupant["id"]))
    assert run(newer) == 0
    assert "Self-test passed:" in capsys.readouterr().out
    assert record.read_text() == "passed\n"
    if command != "install":
        return
    assert host.rollback(box) == release.version
    old = box.at(host.OPT) / release.version / "self-test"
    assert old.exists() == (not legacy)
    if not legacy:
        assert old.read_text() == "passed\n"


def test_a_leftover_self_test_machine_is_no_evidence(
    setup, box, release, tmp_path, monkeypatch, capsys
):
    client, _ = setup
    with monkeypatch.context() as fault:

        def broken(*args, **kwargs):
            raise HostboxError(
                {"code": "internal", "message": "delete broke", "retryable": False}
            )

        fault.setattr(client, "delete", broken)
        assert run(release) == 1
    assert "self-test cleanup failed" in capsys.readouterr().err
    (left,) = client.machines()
    assert left["name"].startswith("hostbox-self-test-")
    retain_execs(box, tmp_path)
    assert run(release) == 1
    output = capsys.readouterr()
    assert "Self-test skipped:" not in output.out
    record = box.at(host.OPT) / release.version / "self-test"
    assert record.read_text() == "pending\n"
    client.settle(client.delete(left["id"], confirm=left["id"]))
    retain_execs(box, tmp_path)
    assert cli.proof.ran_guest(box)


@pytest.mark.parametrize("cmd", ["cat /data/missing", "sleep 10"])
def test_failed_exec_and_owner_machine_cannot_skip_for_capacity(
    setup, box, release, tmp_path, monkeypatch, capsys, cmd
):
    client, _ = setup
    monkeypatch.setattr(cli, "SELF_TEST", {"cmd": cmd, "timeoutSeconds": 1})
    assert run(release) == 1
    assert "the self-test failed:" in capsys.readouterr().err
    assert not client.machines()
    retain_execs(box, tmp_path)
    work = client.settle(client.create({"name": "work", "persistentDiskGiB": 1}))
    assert work["state"] == "running"
    assert client.pool()["slots"]["held"] == 1
    assert run(release) == 1
    output = capsys.readouterr()
    assert "Self-test skipped:" not in output.out
    assert "free one slot, then run the same install command again" in output.err
    assert (box.at(host.OPT) / release.version / "self-test").read_text() == "pending\n"
    assert [m["id"] for m in client.machines()] == [work["id"]]


@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
def test_empty_pool_capacity_refusal_retries_on_every_run(
    setup, box, release, monkeypatch, capsys, pending, persistent
):
    client, _ = setup
    if pending:
        assert run(release) == 0
        cli.proof.save(box, release.version, b"pending\n")
    capsys.readouterr()
    create, calls = client.create, []

    def busy(body):
        calls.append(client.pool()["slots"]["held"])
        if len(calls) == 1 or persistent:
            raise HostboxError(
                {"code": "no_capacity", "message": "busy", "retryable": True}
            )
        return create(body)

    monkeypatch.setattr(client, "create", busy)
    assert run(release) == int(persistent)
    output = capsys.readouterr()
    assert len(calls) >= 2 and not any(calls)
    assert ("Self-test passed:" in output.out) == (not persistent)
    assert ("nothing holds one" in output.err) == persistent
    assert "free one slot" not in output.err


def ran_once(client):
    made = client.settle(client.create({"persistentDiskGiB": 1}))
    assert client.exec(made["id"], {"cmd": "uname -a"})["exitCode"] == 0
    client.settle(client.delete(made["id"], confirm=made["id"]))


def test_the_evidence_query_reads_the_current_schema(setup, tmp_path):
    client, _ = setup
    ran_once(client)
    path = tmp_path / "api.sqlite3"
    with closing(sqlite3.connect(path)) as data:
        (mine,) = data.execute("SELECT install_id FROM meta").fetchone()
        assert evidence.ran_guest(data, mine, 0)
        assert not evidence.ran_guest(data, "another", 0)
        assert not evidence.ran_guest(data, mine, evidence.held(data))


def test_adopted_data_is_no_evidence_until_this_host_runs_a_guest(
    setup, box, release, tmp_path, capsys
):
    client, _ = setup
    host.install(box, release, FACTS)
    ran_once(client)
    database = box.at(host.DATABASE)
    for part in (f"{database}-wal", f"{database}-shm"):
        Path(part).unlink(missing_ok=True)
    with (
        closing(sqlite3.connect(tmp_path / "api.sqlite3")) as theirs,
        closing(sqlite3.connect(database)) as copy,
    ):
        theirs.backup(copy)
    ahead(database)
    assert not cli.may_skip(box)
    client.settle(client.create({"persistentDiskGiB": 1}))
    tarball, digest = packed(release)
    adopt = ["host", "install", "--from", str(tarball), "--sha256", digest, "--adopt"]
    for _ in range(2):
        assert main(adopt) == 1
        output = capsys.readouterr()
        assert "Self-test skipped:" not in output.out
        assert "free one slot" in output.err
    assert box.at(host.INSTALL_ID).read_text().strip() == evidence_id(database)
    assert not cli.may_skip(box)


def evidence_id(path):
    with closing(sqlite3.connect(path)) as data:
        return data.execute("SELECT install_id FROM meta").fetchone()[0]


def test_unreadable_evidence_stops_the_command_and_names_it(
    setup, box, release, capsys
):
    assert run(release) == 0
    capsys.readouterr()
    cli.proof.save(box, release.version, b"pending\n")
    with closing(sqlite3.connect(box.at(host.DATABASE))) as data:
        data.execute("ALTER TABLE execs RENAME COLUMN exit_code TO status")
    before = box.at(host.CONFIG).read_text()
    box.at(host.CONFIG).write_text(f"{before}# repair\n")
    assert run(release) == 1
    output = capsys.readouterr()
    assert "no such column: exit_code" in output.err
    assert str(box.at(host.DATABASE)) in output.err
    assert box.at(host.CONFIG).read_text() == f"{before}# repair\n"


def ahead(database):
    later = _encode(datetime.now(UTC) + timedelta(minutes=5))
    with closing(sqlite3.connect(database)) as data, data:
        data.execute("UPDATE execs SET started_at = ?", (later,))


def test_adopted_execs_dated_ahead_prove_nothing_until_one_runs_here(box):
    database = box.at(host.DATABASE)
    database.parent.mkdir(parents=True)
    Store(database).close()
    exec_row = "INSERT INTO execs VALUES (?, 'm_gone', 'uname -a', 0, 0, 1, ?)"
    with closing(sqlite3.connect(database)) as data, data:
        data.execute(exec_row, ("ex_theirs", _encode(datetime.now(UTC))))
    ahead(database)
    box.at(host.INSTALL_ID).parent.mkdir(parents=True)
    box.at(host.INSTALL_ID).write_text(f"{UUID(int=0)}\n")
    assert not cli.proof.ran_guest(box)
    host.identity(box, adopted=True)
    assert not cli.proof.ran_guest(box)
    host.identity(box, adopted=True)
    assert not cli.proof.ran_guest(box)
    with closing(sqlite3.connect(database)) as data, data:
        data.execute(exec_row, ("ex_mine", _encode(datetime(2000, 1, 1, tzinfo=UTC))))
    assert cli.proof.ran_guest(box)


def a_store(box, exit_code):
    database = box.at(host.DATABASE)
    database.parent.mkdir(parents=True)
    box.at(host.INSTALL_ID).parent.mkdir(parents=True)
    store = Store(database)
    box.at(host.INSTALL_ID).write_text(f"{store.meta.install_id}\n")
    with (writer := sqlite3.connect(database)):
        row = "INSERT INTO execs VALUES ('ex_mine', 'm_gone', 'true', ?, 0, 1, ?)"
        writer.execute(row, (exit_code, _encode(datetime.now(UTC))))
    store.close()
    return database, store.meta.install_id, writer


@pytest.mark.parametrize("reader", ["evidence", "install id"])
def test_the_store_is_read_as_its_last_writer_closes(box, monkeypatch, reader):
    database, install_id, writer = a_store(box, exit_code=0)
    opening = sqlite3.connect

    def closing_as_it_opens(*args, **kwargs):
        writer.close()  # hostboxd stopping folds the WAL in and removes it
        return opening(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", closing_as_it_opens)
    assert (cli.proof.ran_guest(box) if reader == "evidence"
            else host.database_id(database) == install_id)
    assert not Path(f"{database}-shm").exists()


@pytest.mark.parametrize("wal", [True, False])
def test_a_writer_during_the_read_is_not_seen(box, monkeypatch, wal):
    (database, _, held), tried = a_store(box, exit_code=1), []
    wal or held.close()

    def write():  # another install's id and a command that succeeded, at once
        tried.append(True)
        with closing(sqlite3.connect(database, timeout=0)) as other:
            other.executescript("""BEGIN; UPDATE meta SET install_id = 'other';
            UPDATE execs SET exit_code = 0; COMMIT; PRAGMA wal_checkpoint(TRUNCATE)""")

    def tracing(data, *args):  # between the reader's two statements
        data.set_trace_callback(lambda sql: tried or "rowid >" not in sql or write())
        return looked(data, *args)

    looked = evidence.ran_guest
    monkeypatch.setattr(evidence, "ran_guest", tracing)
    assert not cli.proof.ran_guest(box) and tried  # or a writer it locks out
    write()  # and nothing holds the store after it
    held.close()
