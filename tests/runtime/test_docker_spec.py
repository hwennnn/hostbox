import asyncio
import io
import json
import os
import tarfile
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.domain.types import Template
from hostbox.engine.reconciler import RENEW_LEASE
from hostbox.runtime import base, docker
from hostbox.runtime.base import SHELL
from hostbox.runtime.disk_pool import DiskPool, whole_disk
from hostbox.runtime.docker import (
    LAUNCH,
    UID_FLOOR,
    UID_STRIDE,
    DockerRuntime,
    _Exec,
    copy_body,
    create_body,
    disk_tree,
    launched,
)
from hostbox.runtime.held_output import KILLED_ROOM, OUTPUT_CAP


class LimitlessPool(DiskPool):
    def __init__(self, root):
        super().__init__(root)
        self.limited = []

    async def _limit(self, machine_id, project, size_gib):
        self.limited.append((machine_id, project, size_gib))


def test_a_copy_helper_has_no_network_and_cannot_write_its_source():
    config = copy_body("sha256:b", "from", "to", "ours", None, (1, 2))["HostConfig"]
    assert (config["NetworkMode"], config["CapDrop"]) == ("none", ["ALL"])
    assert config["Mounts"][0]["ReadOnly"] and "ReadOnly" not in config["Mounts"][1]


def test_a_copy_helper_is_told_which_range_to_move_the_files_from_and_to():
    body = copy_body("sha256:b", "from", "to", "ours", None, (201000, 200000))
    assert body["Entrypoint"][-2:] == ["201000", "200000"]


def test_create_body_has_every_isolation_setting():
    network = base.NoNetwork()
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, network, {"A": "b"}, False
    )
    assert create_body(spec, 201000) == {
        "Image": "sha256:b",
        "Entrypoint": ["/usr/local/bin/hostbox-init"],
        "User": "201001:201001",
        "Labels": {
            "hostbox.env": '{"A": "b"}',
            "hostbox.install": "ours",
            "hostbox.machine": "m-a",
            "hostbox.instance": "i-a",
            "hostbox.run": "run-1",
            "hostbox.uid": "201000",
        },
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Tmpfs": {
                "/tmp": "rw,exec,nosuid,nodev,size=256m,nr_inodes=65536",
                "/run": "rw,nosuid,nodev,noexec,size=16m,nr_inodes=4096,"
                "uid=201001,gid=201001,mode=0755",
                "/dev/shm": "rw,nosuid,nodev,noexec,size=64m,nr_inodes=4096",
            },
            "Mounts": [
                {"Type": "volume", "Source": "hostbox-disk-m-a", "Target": "/data"}
            ],
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Memory": 256 * 2**20,
            "MemorySwap": 256 * 2**20,
            "NanoCpus": 2 * 10**9,
            "PidsLimit": 512,
            "Ulimits": [{"Name": "nofile", "Soft": 65536, "Hard": 65536}],
            "LogConfig": {
                "Type": "local",
                "Config": {"max-size": "1m", "max-file": "1", "compress": "false"},
            },
        },
    }


def test_create_body_has_no_host_path():
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, base.NoNetwork(), {}, False
    )
    host = create_body(spec, 201000, "hostbox.slice")["HostConfig"]
    assert [(m["Type"], m["Source"]) for m in host["Mounts"]] == [
        ("volume", "hostbox-disk-m-a")
    ]
    assert set(host["Tmpfs"]) == {"/tmp", "/run", "/dev/shm"}
    assert not {"Binds", "Devices", "VolumesFrom", "Privileged"} & host.keys()
    assert not {"PortBindings", "PublishAllPorts", "PidMode", "IpcMode"} & host.keys()


def test_only_a_bare_argv_pays_for_the_launcher():
    assert launched(["bash", "-lc", "true"], "agent") == ["bash", "-lc", "true"]
    assert launched(["cat", "x"], "agent") == [*LAUNCH, "cat", "x"]


def guest_spec(env):
    network = base.NoNetwork()
    return base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, network, env, False
    )


def test_process_1_starts_without_the_machines_env():
    body = create_body(guest_spec({"BASH_ENV": "/data/hook"}), 201000)
    assert "Env" not in body
    assert json.loads(body["Labels"]["hostbox.env"]) == {"BASH_ENV": "/data/hook"}


MACHINE_ENV = {
    "hostbox.env": json.dumps({"BASH_ENV": "/data/hook", "A": "machine"}),
    "hostbox.uid": "201000",
}


def exec_engine(labels=MACHINE_ENV):
    engine, sent, gone = AsyncMock(), [], []

    async def request(method, path, body=None, attach=False, timeout=None):
        if method == "DELETE":
            gone.append(path)
        if gone:
            return 404, None
        if attach:
            reader = asyncio.StreamReader()
            reader.feed_eof()
            return reader, Mock()
        if path.endswith("/exec"):
            sent.append(body)
            return 201, {"Id": "e"}
        if path.startswith("/containers/json"):
            return 200, [{"Id": "c", "Labels": labels}]
        return 200, {"ExitCode": 0, "Running": False, "State": {"OOMKilled": False}}

    engine.request.side_effect = request
    return engine, sent


async def ran(engine, spec):
    handle = await DockerRuntime("ours", engine).exec("i-a", spec)
    await handle.wait()
    return handle


def test_an_agent_exec_gets_the_machines_env_under_its_own():
    engine, sent = exec_engine()
    spec = base.ExecSpec(["cat"], "/", {"A": "exec"}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    env = dict(entry.split("=", 1) for entry in sent[0]["Env"])
    assert (env["A"], env["BASH_ENV"]) == ("exec", "/data/hook")


def test_an_instance_from_before_the_env_label_keeps_its_own_env():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    spec = base.ExecSpec(["cat"], "/", {"A": "exec"}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    env = dict(entry.split("=", 1) for entry in sent[0]["Env"])
    assert env.keys() == {"A", base.EXEC_TOKEN}


def test_an_instance_from_before_the_uid_label_runs_its_users_by_name():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    spec = base.ExecSpec(["cat"], "/", {}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    assert sent[0]["User"] == "agent"


def test_a_graceful_destroy_reaches_an_instance_from_before_the_uid_label():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    asyncio.run(DockerRuntime("ours", engine).destroy_instance("i-a", 1))
    assert [body["User"] for body in sent] == ["agent", "desktop"]


def test_the_lease_is_renewed_by_an_exact_argv_with_no_guest_env():
    engine, sent = exec_engine()
    asyncio.run(ran(engine, RENEW_LEASE))
    assert sent[0]["Cmd"] == ["/usr/bin/touch", "/run/hostbox/lease"]
    assert sent[0]["User"] == "201001:201001"
    assert [entry.split("=")[0] for entry in sent[0]["Env"]] == ["HOSTBOX_EXEC"]


def test_killing_an_init_exec_reads_nothing_of_the_guest():
    async def kill():
        await (await ran(engine, RENEW_LEASE)).kill()

    engine, sent = exec_engine()
    asyncio.run(kill())
    assert sent[1]["Cmd"][: len(SHELL)] == SHELL
    assert (sent[1]["User"], sent[1]["Env"]) == ("201001:201001", [])


def test_the_grace_signal_reads_nothing_of_the_guest():
    engine, sent = exec_engine()
    asyncio.run(DockerRuntime("ours", engine).destroy_instance("i-a", 5))
    assert [body["User"] for body in sent] == ["201000:201000", "201002:201002"]
    for body in sent:
        assert body["Cmd"] == [*SHELL, "kill -TERM -1"]
        assert body["Env"] == []


def exec_ending(*states, code):
    engine, _ = exec_engine()
    states, answer = iter(states), engine.request.side_effect

    async def request(method, path, body=None, **options):
        if path == "/exec/e/json":
            return 200, {"ExitCode": code, "Running": False}
        if path == "/containers/c/json":
            return 200, {"State": next(states)}
        return await answer(method, path, body, **options)

    engine.request.side_effect = request
    return engine


def test_a_late_oom_event_still_marks_the_exit():
    quiet = {"OOMKilled": False, "Running": True}
    engine = exec_ending(quiet, quiet, quiet | {"OOMKilled": True}, code=137)
    spec = base.ExecSpec(["cat"], "/", {}, None, "agent", 1)
    assert asyncio.run(ran(engine, spec)).ended.result().oom_killed


def test_a_plain_kill_is_not_an_oom():
    quiet = {"OOMKilled": False, "Running": True}
    engine = exec_ending(*[quiet] * 30, code=137)
    spec = base.ExecSpec(["cat"], "/", {}, None, "agent", 1)
    assert not asyncio.run(ran(engine, spec)).ended.result().oom_killed


def test_an_exec_lost_with_its_container_ended_by_signal_9():
    engine = exec_ending({"OOMKilled": False, "Running": False}, code=128)
    spec = base.ExecSpec(["cat"], "/", {}, None, "agent", 1)
    assert asyncio.run(ran(engine, spec)).ended.result().signal == 9


def test_cgroup_parent_is_set_only_when_the_config_gives_one():
    network = base.NoNetwork()
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, network, {}, False
    )
    assert "CgroupParent" not in create_body(spec, 201000)["HostConfig"]
    assert create_body(spec, 201000, "hostbox.slice")["HostConfig"]["CgroupParent"] == (
        "hostbox.slice"
    )


def test_ensure_instance_sends_the_cgroup_parent():
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
    )
    layers = ("disk", "upper", "work", "lower")
    engine, sent = volume_engine(*(f"hostbox-{x}-m-a" for x in layers)), {}
    answer = engine.request.side_effect

    async def request(method, path, body=None):
        if path.startswith("/containers/create"):
            sent.update(body["HostConfig"])
            return 404, None
        return await answer(method, path, body)

    engine.request.side_effect = request
    runtime = DockerRuntime("ours", engine, cgroup_parent="hostbox.slice")
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.ensure_instance(spec))
    assert sent["CgroupParent"] == "hostbox.slice"


def test_destroy_passes_the_grace_period():
    engine = AsyncMock()
    engine.request.side_effect = [
        (200, [{"Id": "c", "Labels": {"hostbox.uid": "201000"}}]),
        (409, None),
        (409, None),
        (204, None),
        (204, None),
        (404, None),
    ]
    asyncio.run(DockerRuntime("ours", engine).destroy_instance("i-a", 5))
    assert [call.args[:2] for call in engine.request.call_args_list[1:]] == [
        ("POST", "/containers/c/exec"),
        ("POST", "/containers/c/exec"),
        ("POST", "/containers/c/stop?t=5"),
        ("DELETE", "/containers/c?force=1"),
        ("GET", "/containers/c/json"),
    ]


def volume_engine(*volumes, taken=()):
    engine = AsyncMock()

    async def request(method, path, body=None):
        if method == "POST":
            return 201, {"Mountpoint": f"/v/{body['Name']}/_data"}
        if path.startswith("/volumes?"):
            found = [{"Labels": {"hostbox.uid": str(uid)}} for uid in taken]
            return 200, {"Volumes": found}
        if path.startswith("/containers/json"):
            return 200, []
        return (
            (200, {"Labels": {"hostbox.install": "ours", "hostbox.uid": "201000"}})
            if path.split("/")[-1] in volumes
            else (404, None)
        )

    engine.request.side_effect = request
    return engine


def test_a_disk_is_mounted_nosuid_nodev_over_its_layers():
    engine = volume_engine()
    asyncio.run(DockerRuntime("ours", engine).ensure_disk("m-a", 1, None))
    created = [c.args[2] for c in engine.request.call_args_list if c.args[0] == "POST"]
    assert [body["Name"] for body in created] == [
        "hostbox-upper-m-a",
        "hostbox-work-m-a",
        "hostbox-lower-m-a",
        "hostbox-disk-m-a",
    ]
    assert created[-1]["DriverOpts"] == {
        "type": "overlay",
        "device": "overlay",
        "o": "lowerdir=/v/hostbox-lower-m-a/_data,upperdir=/v/hostbox-upper-m-a/_data,"
        "workdir=/v/hostbox-work-m-a/_data,nosuid,nodev",
    }
    assert all(body["Labels"]["hostbox.install"] == "ours" for body in created)


def disk_labels(engine):
    posted = [c.args[2] for c in engine.request.call_args_list if c.args[0] == "POST"]
    return posted[-1]["Labels"]


def test_a_disk_takes_the_first_uid_range_no_other_disk_holds():
    engine = volume_engine(taken=(201000, 203000))
    asyncio.run(DockerRuntime("ours", engine).ensure_disk("m-a", 1, None))
    assert disk_labels(engine)["hostbox.uid"] == "202000"


def test_disks_made_at_once_never_share_a_range():
    held = []
    engine = volume_engine()
    answer = engine.request.side_effect

    async def request(method, path, body=None):
        await asyncio.sleep(0)
        if method == "POST" and "hostbox.uid" in body["Labels"]:
            held.append(int(body["Labels"]["hostbox.uid"]))
        if path.startswith("/volumes?"):
            await asyncio.sleep(0.01)
            return 200, {"Volumes": [{"Labels": {"hostbox.uid": str(u)}} for u in held]}
        return await answer(method, path, body)

    engine.request.side_effect = request

    async def scenario():
        runtime = DockerRuntime("ours", engine)
        await asyncio.gather(*(runtime.ensure_disk(f"m-{n}", 1, None) for n in "abc"))

    asyncio.run(scenario())
    assert sorted(held) == [201000, 202000, 203000]


def test_a_disk_with_no_uid_range_is_not_launched():
    layers = ("disk", "upper", "work", "lower")
    engine = volume_engine(*(f"hostbox-{x}-m-a" for x in layers))
    answer = engine.request.side_effect

    async def request(method, path, body=None):
        status, reply = await answer(method, path, body)
        if reply and path.endswith("hostbox-disk-m-a"):
            reply = {"Labels": {"hostbox.install": "ours"}}
        return status, reply

    engine.request.side_effect = request
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
    )
    with pytest.raises(base.DiskMissing):
        asyncio.run(DockerRuntime("ours", engine).ensure_instance(spec))


def test_a_pool_disk_is_one_bind_volume_on_its_quota_folder(tmp_path):
    engine = volume_engine()
    pool = LimitlessPool(tmp_path)
    asyncio.run(DockerRuntime("ours", engine, pool=pool).ensure_disk("m-a", 2, None))
    created = [c.args[2] for c in engine.request.call_args_list if c.args[0] == "POST"]
    assert [body["Name"] for body in created] == ["hostbox-disk-m-a"]
    assert created[0]["DriverOpts"] == {
        "type": "none", "o": "bind", "device": str(tmp_path / "disks" / "m-a"),
    }  # fmt: skip
    assert pool.limited == [("m-a", 1, 2)]


def test_a_pool_disk_is_complete_as_one_volume(tmp_path):
    engine = volume_engine("hostbox-disk-m-a")
    runtime = DockerRuntime("ours", engine, pool=LimitlessPool(tmp_path))
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
    )
    engine.request.side_effect = refusing_create(engine.request.side_effect)
    with pytest.raises(base.RuntimeUnavailable, match="no template"):
        asyncio.run(runtime.ensure_instance(spec))


def refusing_create(answer):
    async def request(method, path, body=None):
        if path.startswith("/containers/create"):
            return 404, None
        return await answer(method, path, body)

    return request


def test_a_busy_pool_disk_keeps_its_folder(tmp_path):
    engine = volume_engine("hostbox-disk-m-a")
    answer = engine.request.side_effect

    async def request(method, path, body=None):
        if path.startswith("/containers/json") and "helper" not in path:
            return 200, [{"Id": "c"}]
        return await answer(method, path, body)

    engine.request.side_effect = request
    pool = LimitlessPool(tmp_path)
    folder = pool.folder("m-a")
    folder.mkdir(parents=True)
    runtime = DockerRuntime("ours", engine, pool=pool)
    with pytest.raises(base.DiskBusy):
        asyncio.run(runtime.remove_disk("m-a"))
    assert folder.is_dir()


def test_a_removed_pool_disk_loses_its_folder_before_its_volume(tmp_path):
    engine = volume_engine("hostbox-disk-m-a")
    answer = engine.request.side_effect
    pool = LimitlessPool(tmp_path)
    folder = pool.folder("m-a")
    (folder / "home").mkdir(parents=True)
    gone = []

    async def request(method, path, body=None):
        if path.startswith("/containers/json"):
            return 200, []
        if method == "DELETE":
            gone.append((path, folder.exists()))
        return await answer(method, path, body)

    engine.request.side_effect = request
    asyncio.run(DockerRuntime("ours", engine, pool=pool).remove_disk("m-a"))
    assert gone == [("/volumes/hostbox-disk-m-a", False)]


@pytest.mark.parametrize("containers", [[], [{"Id": "theirs"}]], ids=["idle", "used"])
def test_removing_a_foreign_pool_disk_does_nothing(tmp_path, containers):
    engine = AsyncMock()

    async def request(method, path, body=None):
        theirs = {"Labels": {"hostbox.install": "theirs"}}
        return 200, containers if path.startswith("/containers") else theirs

    engine.request.side_effect = request
    pool = LimitlessPool(tmp_path)
    pool.folder("m-a").mkdir(parents=True)
    asyncio.run(DockerRuntime("ours", engine, pool=pool).remove_disk("m-a"))
    assert pool.folder("m-a").is_dir()
    assert "DELETE" not in [call.args[0] for call in engine.request.call_args_list]


def test_a_folder_with_no_volume_is_a_half_made_disk_and_goes(tmp_path):
    pool = LimitlessPool(tmp_path)
    pool.folder("m-a").mkdir(parents=True)
    asyncio.run(DockerRuntime("ours", volume_engine(), pool=pool).remove_disk("m-a"))
    assert not pool.folder("m-a").exists()


def test_a_pool_disk_counts_what_its_project_holds(tmp_path, monkeypatch):
    tool = tmp_path / "xfs_quota"
    rows = "#0 0 0 0 00 [--------]\n#1 3072 0 1048576 00 [--------]\n\n"
    tool.write_text(f"#!/bin/sh\nprintf '{rows}'\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    uids = {"m-a": UID_FLOOR + UID_STRIDE, "m-b": UID_FLOOR + 3 * UID_STRIDE}
    labels = [{"hostbox.machine": m, "hostbox.uid": str(u)} for m, u in uids.items()]
    engine = AsyncMock()
    engine.request.return_value = (200, {"Volumes": [{"Labels": x} for x in labels]})
    runtime = DockerRuntime("ours", engine, pool=DiskPool(tmp_path))
    assert asyncio.run(runtime.measure_disks()) == {"m-a": 3072 * 1024, "m-b": 0}


def test_a_pool_is_a_claim_of_disk_limit(tmp_path):
    pool = LimitlessPool(tmp_path)
    assert DockerRuntime("ours", Mock(), pool=pool).capabilities().disk_limit
    assert not DockerRuntime("ours", Mock()).capabilities().disk_limit


def test_only_a_pool_gives_a_guest_an_io_limit():
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
    )
    plain = create_body(spec, 201000)["HostConfig"]
    assert not {key for key in plain if key.startswith("Blkio")}
    limited = create_body(spec, 201000, device="/dev/sdb")["HostConfig"]
    assert limited["BlkioDeviceWriteBps"] == [{"Path": "/dev/sdb", "Rate": 50 * 2**20}]
    assert limited["BlkioDeviceReadBps"] == [{"Path": "/dev/sdb", "Rate": 50 * 2**20}]
    assert limited["BlkioDeviceWriteIOps"] == [{"Path": "/dev/sdb", "Rate": 1000}]
    assert limited["BlkioDeviceReadIOps"] == [{"Path": "/dev/sdb", "Rate": 1000}]


def test_io_max_names_the_whole_disk_and_not_a_partition(tmp_path):
    disk = tmp_path / "block" / "sda"
    (disk / "sda3").mkdir(parents=True)
    (disk / "sda3" / "partition").write_text("3")
    assert whole_disk(disk / "sda3") == "/dev/sda"
    assert whole_disk(disk) == "/dev/sda"


@pytest.mark.parametrize(
    "tool",
    ["echo cannot setup path >&2", "echo cannot set limits >&2; exit 1"],
    ids=["exits-0-on-a-filesystem-that-is-not-xfs", "exits-1-with-quotas-off"],
)
def test_a_limit_that_was_not_set_refuses_the_disk(tmp_path, monkeypatch, tool):
    bin = tmp_path / "bin"
    bin.mkdir()
    (bin / "xfs_quota").write_text(f"#!/bin/sh\n{tool}\n")
    (bin / "xfs_quota").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}:{os.environ['PATH']}")
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(DiskPool(tmp_path).make("m-a", 1, 1))


def test_the_home_tree_ends_where_the_engine_stops_reading():
    assert len(disk_tree(201000)) == 4 * tarfile.BLOCKSIZE


def test_home_folders_belong_to_the_machines_own_users():
    tree = tarfile.open(fileobj=io.BytesIO(disk_tree(201000)))
    assert {(m.name, m.uid, m.gid) for m in tree.getmembers()} == {
        ("home", 201000, 201000),
        ("desktop", 201002, 201002),
    }
    assert all(member.isdir() for member in tree.getmembers())


def test_removing_a_disk_takes_the_layers_a_crash_left_behind():
    engine = volume_engine("hostbox-upper-m-a", "hostbox-lower-m-a")
    asyncio.run(DockerRuntime("ours", engine).remove_disk("m-a"))
    removed = [
        c.args[1] for c in engine.request.call_args_list if c.args[0] == "DELETE"
    ]
    assert removed == ["/volumes/hostbox-lower-m-a", "/volumes/hostbox-upper-m-a"]


def test_a_disk_that_lost_a_layer_is_not_launched():
    engine = volume_engine("hostbox-disk-m-a", "hostbox-upper-m-a", "hostbox-work-m-a")
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
    )
    with pytest.raises(base.DiskMissing):
        asyncio.run(DockerRuntime("ours", engine).ensure_instance(spec))


def frame(stream, data):
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


def following(reader, seconds=10, *inspected):
    engine = AsyncMock()
    answers = [(200, {"ExitCode": 0}), (200, {"State": {}})]
    engine.request.side_effect = [*inspected, *answers]
    spec = base.ExecSpec(["true"], "/", {}, None, "agent", seconds)
    runtime = DockerRuntime("ours", engine)
    return _Exec(runtime, "c", "201000:201000", spec, "e", "t", reader, Mock())


@pytest.mark.parametrize(
    "answers",
    [
        [(200, {"ExitCode": 0, "Running": True}), (200, {"State": {}})],
        [(200, {"ExitCode": 0, "Running": False}), (404, None)],
        [(404, None), (404, None)],
    ],
)
def test_an_exec_cut_off_by_a_destroy_reports_the_kill(answers):
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_eof()
        handle = following(reader)
        handle.runtime.engine.request.side_effect = answers
        return await handle.wait()

    assert asyncio.run(scenario()).signal == 9


def test_unread_output_holds_the_first_mib_of_each_stream_and_reports_the_cut():
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(4 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_data(frame(2, b"e" * 10))
        reader.feed_eof()
        handle = following(reader)
        status = await handle.wait()
        held = [chunk async for chunk in handle.output()]
        stdout = b"".join(data for name, data in held if name == "stdout")
        stderr = b"".join(data for name, data in held if name == "stderr")
        assert status.truncated
        assert stdout == b"o" * OUTPUT_CAP
        assert stderr == b"e" * 10

    asyncio.run(scenario())


def test_output_of_exactly_the_cap_is_not_cut():
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(frame(1, b"o" * OUTPUT_CAP))
        reader.feed_eof()
        assert not (await following(reader).wait()).truncated

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "ending",
    [frame(1, b"lost")[:3], frame(1, b"lost")[:8], frame(1, b"lost")[:-2]],
    ids=["in-the-header", "before-the-payload", "in-the-payload"],
)
def test_a_stream_that_ends_inside_a_frame_is_reported_as_cut(ending):
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(frame(1, b"whole") + ending)
        reader.feed_eof()
        handle = following(reader)
        status = await handle.wait()
        assert [chunk async for chunk in handle.output()] == [("stdout", b"whole")]
        assert status.truncated

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "sent, cut",
    [(frame(1, b"lost")[:8], True), (frame(1, b""), False)],
    ids=["promised", "nothing-promised"],
)
def test_a_reset_is_a_cut_only_when_a_header_promised_bytes(sent, cut):
    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(sent)
        handle = following(reader)
        await asyncio.sleep(0.01)
        reader.set_exception(ConnectionResetError())
        assert (await handle.wait()).truncated is cut

    asyncio.run(scenario())


def test_a_reader_paces_the_guest_and_loses_nothing():
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(4 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_eof()
        handle = following(reader)
        output = handle.output()
        first = await anext(output)
        await asyncio.sleep(0.05)
        assert sum(len(data) for _, data in handle.chunks._queue if data) <= OUTPUT_CAP
        assert not handle.ended.done()
        rest = [chunk async for chunk in output]
        assert sum(len(data) for _, data in [first, *rest]) == 4 * OUTPUT_CAP
        assert not (await handle.wait()).truncated

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("running", "size", "exit_code", "kills"),
    [(False, 2 * OUTPUT_CAP, 0, 0), (True, 2 * OUTPUT_CAP, 124, 1)],
)
def test_the_deadline_is_the_commands_alone(running, size, exit_code, kills):
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(2 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_eof()
        handle = following(reader, 0, (200, {"Running": running}))
        handle.runtime.capture = AsyncMock()
        output = handle.output()
        got = len((await anext(output))[1])
        await asyncio.sleep(0.05)
        got += sum([len(data) async for _, data in output])
        assert got == size
        assert (await handle.wait()).exit_code == exit_code
        assert handle.runtime.capture.await_count == kills

    asyncio.run(scenario())


def killed_at_the_deadline(reader):
    handle = following(reader, 0.01, (200, {"Running": True}))
    handle.runtime.capture = AsyncMock()
    return handle


def test_wait_answers_only_when_the_reader_has_drained_a_killed_command():
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(2 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_eof()
        handle = killed_at_the_deadline(reader)
        output = handle.output()
        got = len((await anext(output))[1])
        await asyncio.sleep(0.05)
        assert handle.runtime.capture.await_count == 1
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(handle.wait(), 0.05)
        got += sum([len(data) async for _, data in output])
        status = await handle.wait()
        assert got == 2 * OUTPUT_CAP
        assert (status.exit_code, status.timed_out) == (124, True)
        assert not status.truncated

    asyncio.run(scenario())


def test_the_kill_lands_though_the_engine_holds_it_behind_unread_output():
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(2 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_eof()
        landed = asyncio.Event()

        async def capture(*_):
            while not reader.at_eof():
                await asyncio.sleep(0)
            landed.set()

        handle = killed_at_the_deadline(reader)
        handle.runtime.capture = capture
        await anext(handle.output())
        await asyncio.wait_for(landed.wait(), 1)

    asyncio.run(scenario())


def test_what_a_killed_command_leaves_past_the_room_is_cut_and_reported():
    async def scenario():
        reader = asyncio.StreamReader()
        for _ in range(2 * KILLED_ROOM // 2**16):
            reader.feed_data(frame(1, b"o" * 2**16))
        reader.feed_eof()
        handle = killed_at_the_deadline(reader)
        output = handle.output()
        await anext(output)
        await asyncio.sleep(0.05)
        assert handle.held["stdout"] <= KILLED_ROOM
        [_ async for _ in output]
        assert (await handle.wait()).truncated

    asyncio.run(scenario())


def test_a_command_the_kill_missed_does_not_hold_wait_and_is_reported(monkeypatch):
    monkeypatch.setattr(docker, "KILL_SECONDS", 0.01)

    async def scenario():
        reader = asyncio.StreamReader()
        reader.feed_data(frame(1, b"o"))
        handle = killed_at_the_deadline(reader)
        output = handle.output()
        await anext(output)
        [_ async for _ in output]
        status = await asyncio.wait_for(handle.wait(), 1)
        assert (status.exit_code, status.truncated) == (124, True)

    asyncio.run(scenario())


def test_a_reader_that_keeps_up_gets_every_byte():
    async def scenario():
        reader = asyncio.StreamReader()
        handle = following(reader)
        output = handle.output()
        for _ in range(4 * 16):
            reader.feed_data(frame(1, b"o" * 2**16))
            assert await anext(output) == ("stdout", b"o" * 2**16)
        reader.feed_eof()
        assert not (await handle.wait()).truncated

    asyncio.run(scenario())


def test_templates_are_the_images_template_build_tagged():
    def image(id, template, *tags):
        labels = {"hostbox.template": template}
        return {"Id": f"sha256:{id}", "Labels": labels, "RepoTags": list(tags) or None}

    engine = Mock()
    engine.request = AsyncMock(return_value=(200, [
        image("a" * 64, "base", "hostbox-template-base:latest"),
        image("b" * 64, "base"),
        image("c" * 64, "proof", "somebody-else:latest"),
    ]))  # fmt: skip
    assert asyncio.run(DockerRuntime("ours", engine).list_templates()) == [
        Template(
            id="base", version="a" * 12, digest=f"sha256:{'a' * 64}", desktop=False,
            min_mem_mib=256,
        )
    ]  # fmt: skip
