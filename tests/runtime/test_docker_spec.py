import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import tarfile
from contextlib import suppress
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.domain.types import Template
from hostbox.egress import docker as egress
from hostbox.engine.reconciler import RENEW_LEASE
from hostbox.runtime import base, docker
from hostbox.runtime.base import SHELL
from hostbox.runtime.disk_pool import DiskPool, whole_disk
from hostbox.runtime.docker import (
    LAUNCH,
    SAME,
    DockerRuntime,
    _Exec,
    copy_body,
    create_body,
    disk_tree,
    helper_said,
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
    assert config["Mounts"][0]["ReadOnly"] and not config["Mounts"][1]["ReadOnly"]
    compare = copy_body("sha256:b", "from", "to", "ours", None, (0, 0), SAME)
    assert all(mount["ReadOnly"] for mount in compare["HostConfig"]["Mounts"])


def test_a_copy_helper_has_memory_and_process_limits():
    config = copy_body("sha256:b", "from", "to", "ours", None, (1, 2))["HostConfig"]
    assert config["Memory"] == config["MemorySwap"] == 256 * 2**20
    assert config["PidsLimit"] == 64


def test_what_a_copy_helper_says_is_cut_to_its_last_64_kib():
    async def said():
        reader = asyncio.StreamReader()
        for _ in range(64):
            reader.feed_data(frame(2, b"e" * 2**16))
        reader.feed_data(frame(1, b"4096\n"))
        reader.feed_eof()
        return await helper_said(reader)

    kept = asyncio.run(said())
    assert len(kept) == 2**16 and kept.endswith(b"e4096\n")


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
        "StopSignal": "SIGTERM",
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
                "/run/hostbox-desktop": "rw,nosuid,nodev,noexec,size=1m,nr_inodes=64,"
                "uid=201002,gid=201002,mode=0700",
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
            "OomScoreAdj": 500,
            "Ulimits": [{"Name": "nofile", "Soft": 65536, "Hard": 65536}],
            "LogConfig": {
                "Type": "local",
                "Config": {"max-size": "1m", "max-file": "1", "compress": "false"},
            },
        },
        "Healthcheck": {"Test": ["NONE"]},
    }


def test_only_a_guest_is_first_to_die_when_the_host_runs_out_of_memory():
    proxy = egress.create_body("ours", "img", "hostbox-egress-ours")["HostConfig"]
    dns = egress.deny_dns_body("img", "hostbox-m-a", "ours")["HostConfig"]
    assert base.GUEST_OOM_SCORE_ADJ == 500
    assert "OomScoreAdj" not in proxy and "OomScoreAdj" not in dns


def test_create_body_has_no_host_path():
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, base.NoNetwork(), {}, False
    )
    host = create_body(spec, 201000, "hostbox.slice")["HostConfig"]
    assert [(m["Type"], m["Source"]) for m in host["Mounts"]] == [
        ("volume", "hostbox-disk-m-a")
    ]
    assert set(host["Tmpfs"]) == {"/tmp", "/run", "/run/hostbox-desktop", "/dev/shm"}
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
        if path.startswith("/networks"):
            return 200, []
        if gone:
            return 404, None
        if attach:
            reader = asyncio.StreamReader()
            reader.feed_eof()
            return reader, Mock()
        if path.endswith("/exec"):
            sent.append(body)
            return 201, {"Id": "e"}
        if path.startswith(("/containers/json", "/images/json")):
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


@pytest.mark.parametrize("user", ["agent", "desktop", "init"])
def test_every_exec_gets_its_users_home_over_the_images(user):
    engine, sent = exec_engine()
    for env, home in (({}, base.HOMES[user]), ({"HOME": "/sent"}, "/sent")):
        asyncio.run(ran(engine, base.ExecSpec(["cat"], "/", env, None, user, 1)))
        assert f"HOME={home}" in sent.pop()["Env"]


def stat_engine(links):
    """The engine's answers for a container whose tree has `links` and no other path
    than their parents."""

    async def request(method, path, body=None, bare=False):
        if "path=" not in path:  # the inspect that shows this engine has the container
            return (200, {"Id": "c"}) if links is not None else (404, {})
        if links == "torn":
            return 200, ("HTTP/1.0 200 OK", b"")
        at = path.split("path=")[1].replace("%2F", "/")
        if at not in links and not any(link.startswith(f"{at}/") for link in links):
            return 404, ("HTTP/1.0 404 Not Found", b"")
        if method == "GET":
            buffer, member = io.BytesIO(), tarfile.TarInfo(at.rsplit("/", 1)[1])
            member.type, member.linkname = tarfile.SYMTYPE, links[at][0]
            with tarfile.open(fileobj=buffer, mode="w") as archive:
                archive.addfile(member)
            return 200, ("HTTP/1.0 200 OK", buffer.getvalue())
        mode, target = (1 << 27, links[at][1]) if at in links else (1 << 31, "")
        said = json.dumps({"mode": mode | 0o777, "linkTarget": target}).encode()
        stat = base64.b64encode(said).decode()
        return 200, (f"HTTP/1.0 200 OK\r\nX-Docker-Container-Path-Stat: {stat}", b"")

    engine = AsyncMock()
    engine.request.side_effect = request
    return engine


@pytest.mark.parametrize(("paths", "found"), [
    (["/var/cache", "/spill/"], ("/spill", "/spill", "data", "/data")),
    (["/a/spill/x"], ("/a/spill/x", "/a", "/data", "/data")),
    (["/var/cache", "/b/spill"], None),
])  # fmt: skip
def test_a_declared_path_is_walked_until_a_link(paths, found):
    links = {"/spill": ("data", "/data"), "/a": ("/data", "/data"), "/b/c": ("x", "/x")}
    assert asyncio.run(docker.linked(stat_engine(links), "c", paths)) == found


@pytest.mark.parametrize("links", [None, "torn"], ids=["another engine's", "no stat"])
def test_a_walk_the_engine_cannot_answer_is_never_read_as_no_link(links):
    with pytest.raises(docker.Unwalked):
        asyncio.run(docker.linked(stat_engine(links), "c", ["/spill"]))


def test_the_proxy_the_container_was_given_wins_over_any_env():
    wrong = {"HTTPS_PROXY": "http://wrong.invalid:9", "no_proxy": "*"}
    engine, sent = exec_engine(MACHINE_ENV | {"hostbox.env": json.dumps(wrong)})
    spec = base.ExecSpec(["cat"], "/", {"http_proxy": "x", "A": "a"}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    names = {entry.split("=")[0] for entry in sent[0]["Env"]}
    assert names == {"HOME", "A", "HOSTBOX_EXEC"}


def test_an_instance_from_before_the_env_label_keeps_its_own_env():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    spec = base.ExecSpec(["cat"], "/", {"A": "exec"}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    env = dict(entry.split("=", 1) for entry in sent[0]["Env"])
    assert env.keys() == {"HOME", "A", base.EXEC_TOKEN}


def test_an_instance_from_before_the_uid_label_runs_its_users_by_name():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    spec = base.ExecSpec(["cat"], "/", {}, None, "agent", 1)
    asyncio.run(ran(engine, spec))
    assert sent[0]["User"] == "agent"


def test_a_graceful_destroy_reaches_an_instance_from_before_the_uid_label():
    engine, sent = exec_engine(labels={"hostbox.instance": "i-a"})
    asyncio.run(DockerRuntime("ours", engine).destroy_instance("i-a", 1))
    assert [body["User"] for body in sent] == ["desktop", "agent", "desktop"]


def test_the_lease_is_renewed_by_an_exact_argv_with_no_guest_env():
    engine, sent = exec_engine()
    asyncio.run(ran(engine, RENEW_LEASE))
    assert sent[0]["Cmd"] == ["/usr/bin/touch", "/run/hostbox/lease"]
    assert sent[0]["User"] == "201001:201001"
    assert sent[0]["Env"][0] == "HOME=/"
    assert [entry.split("=")[0] for entry in sent[0]["Env"]] == ["HOME", "HOSTBOX_EXEC"]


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
    desktop, agent = "201002:201002", "201000:201000"
    assert [body["User"] for body in sent] == [desktop, agent, desktop]
    kills = ["kill -TERM -1"] * 2
    assert [body["Cmd"][-1] for body in sent] == [base.STOP_SCREEN, *kills]
    for body in sent:
        assert body["Cmd"][:-1] == SHELL
        assert body["Env"] == []


def test_a_screen_stop_that_hangs_holds_the_container_stop_its_budget(monkeypatch):
    screen = ("desktop", base.STOP_SCREEN, 0.3)
    monkeypatch.setattr(base, "GRACE", (screen, *base.GRACE[1:]))
    engine, sent = exec_engine()
    answer, stopped = engine.request.side_effect, []

    async def request(method, path, body=None, attach=False, timeout=None):
        if attach and sent[-1]["Cmd"][-1] == base.STOP_SCREEN:
            return asyncio.StreamReader(), Mock()  # it never ends
        if "/stop?" in path:
            stopped.append(asyncio.get_running_loop().time())
        return await answer(method, path, body, attach, timeout)

    async def destroy():
        began = asyncio.get_running_loop().time()
        runtime = DockerRuntime("ours", engine).destroy_instance("i-a", 5)
        with suppress(TimeoutError):
            await asyncio.wait_for(runtime, 3)
        assert stopped, "the container stop waited past the screen stop's budget"
        assert 0.3 <= stopped[0] - began < 1

    engine.request.side_effect = request
    asyncio.run(destroy())
    assert [body["Cmd"][-1] for body in sent][1:] == ["kill -TERM -1"] * 2


def test_a_slow_exec_start_counts_against_each_grace_steps_budget(monkeypatch):
    steps = tuple((user, command, 0.2) for user, command, _ in base.GRACE)
    monkeypatch.setattr(base, "GRACE", steps)
    engine, _ = exec_engine()
    answer, times = engine.request.side_effect, []

    async def request(method, path, body=None, attach=False, timeout=None):
        if path.endswith("/start"):
            await asyncio.sleep(5)  # an engine slow to start the exec
        if "/stop?" in path:
            times.append(asyncio.get_running_loop().time())
        return await answer(method, path, body, attach, timeout)

    async def destroy():
        began = asyncio.get_running_loop().time()
        runtime = DockerRuntime("ours", engine).destroy_instance("i-a", 5)
        with suppress(TimeoutError):
            await asyncio.wait_for(runtime, 3)
        assert times, "the container stop waited on the exec starts"
        assert times[0] - began < 0.2 * len(steps) + 0.5

    engine.request.side_effect = request
    asyncio.run(destroy())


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
        (409, None),
        (204, None),
        (204, None),
        (404, None),
        (200, []),
    ]
    asyncio.run(DockerRuntime("ours", engine).destroy_instance("i-a", 5))
    assert [call.args[:2] for call in engine.request.call_args_list[1:7]] == [
        *[("POST", "/containers/c/exec")] * 3,
        ("POST", "/containers/c/stop?signal=SIGTERM&t=5"),
        ("DELETE", "/containers/c?v=1&force=1"),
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
        if path.startswith(("/containers/json", "/images/json")):
            return 200, []
        if path.startswith("/images/sha256"):
            return 200, {"Config": {}}
        return (
            (200, {"Labels": {"hostbox.install": "ours", "hostbox.uid": "201000"}})
            if path.split("/")[-1] in volumes
            else (404, None)
        )

    engine.request.side_effect = request
    return engine


@pytest.mark.usefixtures("no_volume_holders")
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


@pytest.mark.usefixtures("no_volume_holders")
def test_a_disk_takes_the_first_uid_range_no_other_disk_holds():
    engine = volume_engine(taken=(201000, 203000))
    asyncio.run(DockerRuntime("ours", engine).ensure_disk("m-a", 1, None))
    assert disk_labels(engine)["hostbox.uid"] == "202000"


@pytest.mark.usefixtures("no_volume_holders")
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
        if path.startswith(("/containers/json", "/images/json")):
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
    os.utime(pool.folder("m-a"), (0, 0))  # once nothing has changed it for a tick
    asyncio.run(DockerRuntime("ours", volume_engine(), pool=pool).remove_disk("m-a"))
    assert not pool.folder("m-a").exists()


def test_a_pool_disk_counts_what_its_project_holds(tmp_path, monkeypatch):
    tool = tmp_path / "xfs_quota"
    rows = "#0 0 0 0 00 [--------]\n#1 3072 0 1048576 00 [--------]\n\n"
    tool.write_text(f"#!/bin/sh\nprintf '{rows}'\n")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    uids = {"m-a": 201_000, "m-b": 203_000}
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
    def image(id, template, *tags, **labels):
        labels = {"hostbox.template": template} | labels
        return {"Id": f"sha256:{id}", "Labels": labels, "RepoTags": list(tags) or None}

    hosts = {"hostbox.egress_hosts": '["pypi.org"]'}
    engine = Mock()
    engine.request = AsyncMock(return_value=(200, [
        image("a" * 64, "base", "hostbox-template-base:latest"),
        image("b" * 64, "base"),
        image("c" * 64, "proof", "somebody-else:latest"),
        image("d" * 64, "agent", "hostbox-template-agent:latest", **hosts)
        | {"Size": 2**31},
        image("e" * 64, "bad", "hostbox-template-bad:latest",
              **{"hostbox.egress_hosts": '"pypi.org"'}),
        image("f" * 64, "desktop", "hostbox-template-desktop:latest",
              **{"hostbox.vcpus": "2"}),
        image("0" * 64, "nocpu", "hostbox-template-nocpu:latest",
              **{"hostbox.vcpus": "0"}),
    ]))  # fmt: skip
    assert asyncio.run(DockerRuntime("ours", engine).list_templates()) == [
        Template(
            id="base", version="a" * 12, digest=f"sha256:{'a' * 64}", desktop=False,
            min_mem_mib=256,
        ),
        Template(
            id="agent", version="d" * 12, digest=f"sha256:{'d' * 64}", desktop=False,
            min_mem_mib=256, egress_hosts=("pypi.org",), bytes=2**31,
        ),
        Template(
            id="desktop", version="f" * 12, digest=f"sha256:{'f' * 64}", desktop=False,
            min_mem_mib=256, vcpus=2,
        ),
    ]  # fmt: skip


@pytest.mark.skipif(not sys.get_int_max_str_digits(), reason="no integer digit limit")
def test_unreadable_cpu_count_does_not_hide_other_templates():
    image = {
        "Id": f"sha256:{'a' * 64}",
        "Labels": {"hostbox.template": "base"},
        "RepoTags": ["hostbox-template-base:latest"],
    }
    too_long = "9" * (sys.get_int_max_str_digits() + 1)
    bad = {
        "Id": f"sha256:{'b' * 64}",
        "Labels": {"hostbox.template": "bad", "hostbox.vcpus": too_long},
        "RepoTags": ["hostbox-template-bad:latest"],
    }
    engine = Mock()
    engine.request = AsyncMock(return_value=(200, [bad, image]))
    listed = asyncio.run(DockerRuntime("ours", engine).list_templates())
    assert [template.id for template in listed] == ["base"]


def test_an_image_listed_by_the_label_filter_without_the_label_is_no_template():
    # Docker 29 on the containerd image store lists an image that an import or a
    # removal is part way through under the filter, with its labels empty.
    base = {"Id": f"sha256:{'a' * 64}", "Labels": {"hostbox.template": "base"},
            "RepoTags": ["hostbox-template-base:latest"]}  # fmt: skip
    torn = {"Id": f"sha256:{'b' * 64}", "Labels": {}, "RepoTags": ["other:x"]}
    engine = Mock()
    listing = [base, torn | {"Labels": None}, torn]
    engine.request = AsyncMock(return_value=(200, listing))
    listed = asyncio.run(DockerRuntime("ours", engine).list_templates())
    assert [x.version for x in listed] == ["a" * 12]


def test_every_version_template_build_tagged_is_listed_and_latest_last():
    def image(id, created, *tags):
        labels = {"hostbox.template": "base"}
        return {"Id": f"sha256:{id}", "Labels": labels, "RepoTags": list(tags),
                "Created": created}  # fmt: skip

    engine = Mock()
    engine.request = AsyncMock(return_value=(200, [
        image("a" * 64, 3, "hostbox-template-base:latest",
              f"hostbox-template-base:{'a' * 12}"),
        image("b" * 64, 1, f"hostbox-template-base:{'b' * 12}"),
        image("c" * 64, 4, f"hostbox-template-base:{'c' * 12}"),
        image("e" * 64, 5, f"hostbox-template-base:{'f' * 12}"),
        image("f" * 64, 6, "hostbox-template-other:" + "f" * 12),
        image("9" * 64, 7),
    ]))  # fmt: skip
    listed = asyncio.run(DockerRuntime("ours", engine).list_templates())
    assert [x.version for x in listed] == ["b" * 12, "c" * 12, "a" * 12]


@pytest.mark.docker
def test_a_templates_egress_hosts_come_from_its_image_label():
    id = f"egress-{os.urandom(4).hex()}"
    tag = f"hostbox-template-{id}:latest"
    hosts = json.dumps(["api.anthropic.com", "pypi.org"])
    argv = ["docker", "build", "-q", "-t", tag, "--label", f"hostbox.template={id}"]
    argv += ["--label", f"hostbox.egress_hosts={hosts}", "-"]
    subprocess.run(argv, input=b"FROM scratch\n", check=True, capture_output=True)
    try:
        listed = asyncio.run(DockerRuntime("ours").list_templates())
        (found,) = [x for x in listed if x.id == id]
        assert found.egress_hosts == ("api.anthropic.com", "pypi.org")
    finally:
        subprocess.run(["docker", "rmi", tag], check=True, capture_output=True)

def test_a_proxied_guest_joins_its_network_at_3_and_is_told_the_proxy():
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256,
        base.ProxyOnly(("pypi.org",)), {}, False,
    )  # fmt: skip
    network = ("hostbox-m-a", "10.201.0.2", "10.201.0.3", {})
    body = create_body(spec, 201000, network=network)
    assert body["HostConfig"]["NetworkMode"] == "hostbox-m-a"
    endpoint = body["NetworkingConfig"]["EndpointsConfig"]["hostbox-m-a"]
    assert endpoint == {"IPAMConfig": {"IPv4Address": "10.201.0.3"}}
    url = "http://10.201.0.2:3128"
    names = ["HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy"]
    assert body["Env"] == [f"{name}={url}" for name in names]


def test_a_guest_with_a_secret_holds_its_placeholder_and_trusts_the_bundle():
    env = {"KEY": "mine", "SSL_CERT_FILE": "/elsewhere", "OTHER": "kept"}
    spec = base.InstanceSpec(
        "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256,
        base.ProxyOnly(("api.example",), ("KEY",)), env, False,
    )  # fmt: skip
    chosen = {"KEY": "hostboxsec_" + "0" * 32}
    body = create_body(spec, 201000, network=("n", "10.201.0.2", "10.201.0.3", chosen))
    assert f"KEY={chosen['KEY']}" in body["Env"]
    assert [e for e in body["Env"] if e.endswith("=/run/hostbox/certs.pem")] == [
        f"{name}=/run/hostbox/certs.pem" for name in docker.TRUST]
    assert json.loads(body["Labels"][docker.ENV]) == {"OTHER": "kept"}
    labels = {"hostbox.machine": "m-a", egress.HOSTS: '["api.example"]',
              egress.SECRETS: json.dumps(chosen | {"GONE": "hostboxsec_x"})}
    network = {"Labels": labels, "IPAM": {"Config": [{"Subnet": "10.201.0.0/29"}]}}
    given = {"hosts": ["api.example"], "header": "Authorization", "value": "Bearer v"}
    found = egress.policy([network], {"KEY": given}.get)
    assert found[0]["secrets"] == [{"placeholder": chosen["KEY"]} | given]
    assert "secrets" not in egress.policy([network])[0]
