import asyncio
import functools
import time
from contextlib import suppress
from dataclasses import replace

import pytest

from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.host.plan import Refused
from hostbox.runtime import base, fake, firecracker
from hostbox.runtime.fake import COUNTER, TRAP_TERM, Crashed, FakeHost, FakeRuntime

HANG_GUARD_SECONDS = 30


def contract(test):
    @functools.wraps(test)
    def run_test(*args, **kwargs):
        run = test(*args, **kwargs)
        return asyncio.run(asyncio.wait_for(run, HANG_GUARD_SECONDS))

    return run_test


@pytest.fixture(
    params=[
        True,
        False,
        pytest.param("docker", marks=pytest.mark.docker),
        pytest.param("firecracker", marks=pytest.mark.kvm),
    ],
    ids=["fake-suspend-on", "fake-suspend-off", "docker", "firecracker"],
)
def make_runtime(request):
    if request.param in ("docker", "firecracker"):
        return request.getfixturevalue(f"{request.param}_runtimes")
    return FakeRun(Capabilities(request.param, False, True, False, 0))


class FakeRun:
    guest_write_seconds = 1

    def __init__(self, capabilities):
        self.capabilities, self.host = capabilities, FakeHost()

    def __call__(self, install_id="ours"):
        base_template = Template(
            id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
        )
        return FakeRuntime(self.capabilities, install_id, self.host, (base_template,))


@pytest.fixture
def runtime(make_runtime):
    return make_runtime()


@pytest.fixture
def deadline(make_runtime):
    """How long a guest may take to write its output, as a command's deadline."""
    return make_runtime.guest_write_seconds


def spec(runtime, instance="i-a", machine="m-a"):
    install = runtime.install_id
    network = base.NoNetwork()
    digest = getattr(runtime, "digest", "sha256:b")
    return base.InstanceSpec(
        instance, machine, install, "run-1", digest, 1, 256, network, {}, False
    )


@contract
async def test_list_templates_has_what_can_be_launched(runtime):
    found = {template.id: template for template in await runtime.list_templates()}
    await runtime.ensure_disk("m-a", 1, None)
    chosen = replace(spec(runtime), template_digest=found["base"].digest)
    assert (await runtime.ensure_instance(chosen)).machine_id == "m-a"


async def launch(runtime, instance="i-a", machine="m-a"):
    await runtime.ensure_disk(machine, 1, None)
    return await runtime.ensure_instance(spec(runtime, instance, machine))


async def instance_ids(runtime):
    return [status.instance_id for status in await runtime.list_instances()]


async def disk_ids(runtime):
    return [disk.machine_id for disk in await runtime.list_disks()]


def guest(line):
    return base.ExecSpec(["bash", "-lc", line], "/data", {}, None, "agent", 60)


async def sh(runtime, line, instance="i-a", **exec_fields):
    handle = await runtime.exec(instance, replace(guest(line), **exec_fields))
    output = {"stdout": b"", "stderr": b""}
    async for stream, chunk in handle.output():
        output[stream] += chunk
    return await handle.wait(), output["stdout"], output["stderr"]


async def appears(runtime, path):
    while (await sh(runtime, f"cat {path}"))[0].exit_code != 0:
        await asyncio.sleep(0.01)


async def arm_term_trap(runtime):
    await runtime.exec("i-a", guest(TRAP_TERM))
    await appears(runtime, "/data/armed")


async def counts(runtime, at_least, instance="i-a"):
    while True:
        lines = (await sh(runtime, "cat /data/count", instance))[1].splitlines()
        if len(lines) >= at_least:
            return lines
        await asyncio.sleep(0.01)


async def suspended_counter(runtime):
    if not runtime.capabilities().suspend:
        pytest.skip("this runtime does not claim suspend")
    await launch(runtime)
    await runtime.exec("i-a", guest(COUNTER))
    await counts(runtime, 3)
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    assert await instance_ids(runtime) == []
    return await counts_on_disk(runtime), replace(spec(runtime), restore=True)


async def counts_on_disk(runtime):
    await runtime.ensure_instance(spec(runtime, "i-reader"))
    lines = await counts(runtime, 0, "i-reader")
    await runtime.destroy_instance("i-reader")
    return lines


def assert_one_process_counted_on(lines):
    pids, numbers = zip(*(line.split() for line in lines), strict=True)
    assert len(set(pids)) == 1
    assert [int(number) for number in numbers] == list(range(1, len(lines) + 1))


@contract
async def test_makes_and_removes_are_idempotent(runtime):
    first = await launch(runtime)
    assert await launch(runtime) == first
    assert await disk_ids(runtime) == ["m-a"]
    assert await instance_ids(runtime) == ["i-a"]

    for _ in range(2):
        await runtime.destroy_instance("i-a")
        await runtime.remove_disk("m-a")
        await runtime.remove_image("m-a")
    assert await instance_ids(runtime) == []
    assert await disk_ids(runtime) == []
    assert await runtime.list_snapshots() == []


async def once(runtime, machine, line):
    await runtime.ensure_instance(spec(runtime, "i-once", machine))
    said = (await sh(runtime, line, "i-once"))[1]
    await runtime.destroy_instance("i-once")
    return said.strip()


@contract
async def test_snapshot_is_a_copy_and_outlives_its_source(make_runtime):
    runtime = make_runtime()
    await runtime.ensure_disk("m-a", 1, None)
    await once(runtime, "m-a", "echo first > /data/file")
    size = await runtime.save_snapshot("m-a", "sn-a")
    await once(runtime, "m-a", "echo second > /data/file")
    assert await runtime.save_snapshot("m-a", "sn-a") == size

    await runtime.ensure_disk("m-b", 1, "sn-a")
    assert await once(runtime, "m-b", "cat /data/file") == b"first"
    await once(runtime, "m-b", "echo third > /data/file")
    assert await once(runtime, "m-b", "cat /data/file") == b"third"
    await runtime.remove_disk("m-a")
    assert await runtime.list_snapshots() == [base.SnapshotInfo("sn-a", size)]
    await runtime.ensure_disk("m-c", 1, "sn-a")
    assert await once(runtime, "m-c", "cat /data/file") == b"first"

    theirs = make_runtime("theirs")
    await theirs.remove_snapshot("sn-a")
    assert await theirs.list_snapshots() == []
    assert "snapshot" in [f.kind for f in await theirs.list_foreign()]
    for _ in range(2):
        await runtime.remove_snapshot("sn-a")
    assert await runtime.list_snapshots() == []
    assert await once(runtime, "m-c", "cat /data/file") == b"first"


@contract
async def test_a_snapshot_is_what_was_written_not_what_was_asked(runtime):
    await runtime.ensure_disk("m-a", 1, None)
    empty = await runtime.save_snapshot("m-a", "sn-empty")
    assert empty < 2**20
    await once(runtime, "m-a", "head -c 2M /dev/zero > /data/big")
    written = await runtime.save_snapshot("m-a", "sn-written")
    assert empty + 2**20 <= written < 2**30
    sizes = {s.snapshot_id: s.size_bytes for s in await runtime.list_snapshots()}
    assert sizes == {"sn-empty": empty, "sn-written": written}


@contract
async def test_a_snapshot_needs_a_disk_at_rest_and_a_disk_needs_its_snapshot(runtime):
    with pytest.raises(base.DiskMissing):
        await runtime.save_snapshot("m-a", "sn-a")
    with pytest.raises(base.DiskMissing):
        await runtime.ensure_disk("m-a", 1, "sn-a")
    assert await disk_ids(runtime) == []
    await launch(runtime)
    with pytest.raises(base.DiskBusy):
        await runtime.save_snapshot("m-a", "sn-a")
    assert await runtime.list_snapshots() == []


@contract
async def test_one_instance_per_disk(runtime):
    await launch(runtime)
    with pytest.raises(base.DiskBusy):
        await runtime.ensure_instance(spec(runtime, "i-b"))


@contract
async def test_remove_disk_is_refused_while_an_instance_exists(runtime):
    await launch(runtime)
    with pytest.raises(base.DiskBusy) as refused:
        await runtime.remove_disk("m-a")
    assert refused.value.machine_id == "m-a"
    assert await disk_ids(runtime) == ["m-a"]

    if runtime.capabilities().suspend:
        await runtime.suspend_instance("i-a")
        with pytest.raises(base.DiskBusy):
            await runtime.remove_disk("m-a")
        assert await disk_ids(runtime) == ["m-a"]

    await runtime.destroy_instance("i-a")
    await runtime.remove_disk("m-a")
    assert await disk_ids(runtime) == []


@pytest.mark.parametrize("restore", [False, True], ids=["start", "restore"])
@contract
async def test_ensure_instance_never_makes_a_disk(runtime, restore):
    with pytest.raises(base.DiskMissing) as refused:
        await runtime.ensure_instance(replace(spec(runtime), restore=restore))
    assert refused.value.machine_id == "m-a"
    assert await disk_ids(runtime) == []
    assert await instance_ids(runtime) == []


@contract
async def test_a_missing_disk_leaves_the_memory_image(runtime):
    if not runtime.capabilities().suspend:
        pytest.skip("this runtime does not claim suspend")
    await launch(runtime)
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await runtime.remove_disk("m-a")
    with pytest.raises(base.DiskMissing):
        await runtime.ensure_instance(replace(spec(runtime), restore=True))
    assert await instance_ids(runtime) == []
    assert [image.machine_id for image in await runtime.list_images()] == ["m-a"]


@contract
async def test_suspended_instance_is_listed_until_destroyed(runtime):
    if not runtime.capabilities().suspend:
        pytest.skip("this runtime does not claim suspend")
    restore = replace(spec(runtime), restore=True)
    await launch(runtime)
    await runtime.suspend_instance("i-a")

    listed = await runtime.list_instances()
    assert [(s.instance_id, s.phase) for s in listed] == [("i-a", "exited")]
    assert [image.machine_id for image in await runtime.list_images()] == ["m-a"]
    with pytest.raises(base.RuntimeUnavailable):
        await sh(runtime, "pwd")
    assert (await runtime.ensure_instance(restore)).phase == "exited"
    with pytest.raises(base.DiskBusy):
        await runtime.ensure_instance(replace(restore, instance_id="i-b"))
    assert [image.machine_id for image in await runtime.list_images()] == ["m-a"]

    await runtime.destroy_instance("i-a")
    assert await instance_ids(runtime) == []
    assert (await runtime.ensure_instance(restore)).phase == "ready"


@contract
async def test_suspend_refused_without_capability(runtime):
    if runtime.capabilities().suspend:
        pytest.skip("this runtime claims suspend")
    await launch(runtime)
    with pytest.raises(base.Unsupported) as refused:
        await runtime.suspend_instance("i-a")
    assert refused.value.capability == "suspend"
    assert await instance_ids(runtime) == ["i-a"]
    assert await runtime.list_images() == []


async def clock_offset(runtime):
    """How far the guest's clock lies outside the time the host took to read it."""
    before, (status, out, _) = time.time(), await sh(runtime, "date +%s.%N")
    guest, after = float(out), time.time()
    assert status.exit_code == 0
    return min(guest - before, 0) + max(guest - after, 0)


@contract
async def test_a_guest_has_the_hosts_clock_after_a_boot_and_a_restore(runtime):
    await launch(runtime)
    assert abs(await clock_offset(runtime)) < 0.5
    if not runtime.capabilities().suspend:
        return
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await asyncio.sleep(3)
    await runtime.ensure_instance(replace(spec(runtime), restore=True))
    assert abs(await clock_offset(runtime)) < 0.5
    await runtime.destroy_instance("i-a")


@contract
async def test_a_memory_image_restores_once(runtime):
    if not runtime.capabilities().suspend:
        pytest.skip("this runtime does not claim suspend")
    restore = replace(spec(runtime), restore=True)
    await launch(runtime)
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    assert await instance_ids(runtime) == []
    assert [image.machine_id for image in await runtime.list_images()] == ["m-a"]

    assert (await runtime.ensure_instance(restore)).phase == "ready"
    assert await runtime.ensure_instance(restore)
    assert await runtime.list_images() == []
    await runtime.destroy_instance("i-a")
    with pytest.raises(base.ImageMissing):
        await runtime.ensure_instance(restore)


@contract
async def test_suspend_keeps_the_processes(runtime):
    suspended, restore = await suspended_counter(runtime)
    await runtime.ensure_instance(restore)
    assert_one_process_counted_on(await counts(runtime, len(suspended) + 2))
    assert await runtime.list_images() == []


@contract
async def test_restored_guest_never_runs_beside_its_image(runtime):
    suspended, restore = await suspended_counter(runtime)

    runtime.faults.stop_restore = "load"
    with pytest.raises(Crashed):
        await runtime.ensure_instance(restore)
    assert [image.machine_id for image in await runtime.list_images()] == ["m-a"]
    runtime.lose_every_instance()
    assert await counts_on_disk(runtime) == suspended

    runtime.faults.stop_restore = "removal"
    with pytest.raises(Crashed):
        await runtime.ensure_instance(restore)
    assert await runtime.list_images() == []
    with pytest.raises(base.RuntimeUnavailable):
        await sh(runtime, "cat /data/count")
    assert (await runtime.ensure_instance(restore)).phase == "ready"
    assert_one_process_counted_on(await counts(runtime, len(suspended) + 2))

    runtime.lose_every_instance()
    with pytest.raises(base.ImageMissing):
        await runtime.ensure_instance(restore)


@contract
async def test_a_call_that_finds_the_guest_paused_finishes_the_restore(runtime):
    _, restore = await suspended_counter(runtime)
    runtime.faults.stop_restore = "load"
    with pytest.raises(Crashed):
        await runtime.ensure_instance(restore)
    assert (await runtime.ensure_instance(restore)).phase == "ready"
    assert await runtime.list_images() == []


@contract
async def test_a_paused_guest_gets_no_grace_period(runtime):
    await launch(runtime)
    await arm_term_trap(runtime)
    _, restore = await suspended_counter(runtime)
    runtime.faults.stop_restore = "load"
    with pytest.raises(Crashed):
        await runtime.ensure_instance(restore)
    await runtime.destroy_instance("i-a", grace_seconds=5)
    await runtime.ensure_instance(spec(runtime, "i-reader"))
    assert (await sh(runtime, "cat /data/term", "i-reader"))[0].exit_code == 1


@contract
async def test_stop_loses_memory_and_keeps_the_disk(runtime):
    await launch(runtime)
    await sh(runtime, "echo kept > /data/kept")
    await sh(runtime, "echo lost > /tmp/lost")
    assert (await sh(runtime, "cat /tmp/lost"))[1] == b"lost\n"
    await runtime.destroy_instance("i-a")
    await launch(runtime, "i-b")
    assert (await sh(runtime, "cat /data/kept", "i-b"))[1] == b"kept\n"
    assert (await sh(runtime, "cat /tmp/lost", "i-b"))[0].exit_code == 1


@contract
async def test_root_filesystem_is_read_only(runtime):
    await launch(runtime)
    assert (await sh(runtime, "touch /usr/x"))[0].exit_code != 0
    assert (await sh(runtime, "touch /data/x"))[0].exit_code == 0
    mounts = (await sh(runtime, "cat /proc/mounts"))[1].decode().splitlines()
    root = [line.split() for line in mounts if line.split()[1] == "/"][-1]
    assert "ro" in root[3].split(",")


@contract
async def test_a_guest_has_the_dev_links_a_shell_uses(runtime):
    if isinstance(runtime, FakeRuntime):
        pytest.skip("the fake runs no shell of its own")
    await launch(runtime)
    line = ("read -r a b < <(echo 1 2); echo $a$b; echo x >/dev/stderr; "
            "echo y | cat /dev/stdin")
    status, out, err = await sh(runtime, f"bash -c {line!r}")
    assert (status.exit_code, out, err) == (0, b"12\ny\n", b"x\n")


@contract
async def test_memory_is_a_hard_limit(runtime):
    await launch(runtime)
    await launch(runtime, "i-b", "m-b")
    limit = spec(runtime).mem_mib
    allocate = "head -c {}M /dev/zero | tail > /dev/null"
    assert (await sh(runtime, allocate.format(limit - 64)))[0].exit_code == 0
    assert (await sh(runtime, allocate.format(limit + 64)))[0].oom_killed
    assert (await sh(runtime, "pwd", "i-b"))[0].exit_code == 0


@contract
async def test_disk_limit_refuses_a_write_past_the_size(runtime):
    if not runtime.capabilities().disk_limit:
        pytest.skip("this runtime does not claim disk_limit")
    await launch(runtime)
    assert (await sh(runtime, "fallocate -l 600M /data/a"))[0].exit_code == 0

    status, _, stderr = await sh(runtime, "fallocate -l 600M /data/b")
    assert status.exit_code != 0
    assert b"No space left on device" in stderr
    assert (await sh(runtime, "fallocate -l 600M /data/a"))[0].exit_code == 0
    assert (await sh(runtime, "fallocate -l 2048M /data/big"))[0].exit_code != 0


@contract
async def test_disk_use_is_what_was_written_not_what_was_asked(runtime, make_runtime):
    await launch(runtime)
    empty = (await runtime.measure_disks()).get("m-a", 0)
    assert empty < 2**20
    assert (await sh(runtime, "head -c 2M /dev/zero > /data/big"))[0].exit_code == 0
    assert (await sh(runtime, "sync"))[0].exit_code == 0
    assert (await runtime.measure_disks())["m-a"] >= empty + 2**20
    assert "m-a" not in await make_runtime("theirs").measure_disks()


@contract
async def test_stats_read_a_guest_and_refuse_a_missing_one(runtime):
    await launch(runtime)
    stats = await runtime.stats("i-a")
    assert stats.mem_limit_bytes == 256 * 2**20
    assert 0 <= stats.mem_bytes < stats.mem_limit_bytes
    assert stats.pids >= 1 and stats.cpu_seconds >= 0
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.stats("i-none")


@pytest.mark.parametrize(("grace", "exit_code"), [(5, 0), (0, 1)])
@contract
async def test_process_one_gets_the_grace_period(runtime, grace, exit_code):
    await launch(runtime)
    await arm_term_trap(runtime)
    await runtime.destroy_instance("i-a", grace_seconds=grace)
    await launch(runtime, "i-b")
    assert (await sh(runtime, "cat /data/term", "i-b"))[0].exit_code == exit_code


@contract
async def test_exec_honours_cwd_env_and_user(runtime):
    env = {"FROM_MACHINE": "machine", "BOTH": "machine"}
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(replace(spec(runtime), env=env))
    fields = {"cwd": "/tmp", "env": {"BOTH": "exec"}, "user": "desktop"}

    assert (await sh(runtime, "pwd", **fields))[1] == b"/tmp\n"
    assert (await sh(runtime, "id -un", **fields))[1] == b"desktop\n"
    assert (await sh(runtime, "printenv FROM_MACHINE"))[1] == b"machine\n"
    for user in ("desktop", "init"):
        status, out, _ = await sh(runtime, "printenv FROM_MACHINE", user=user)
        assert status.exit_code == 1 and out == b""
    assert (await sh(runtime, "printenv BOTH", **fields))[1] == b"exec\n"
    assert (await sh(runtime, "printenv NOT_SET", **fields))[0].exit_code == 1
    await sh(runtime, "echo here > note", **fields)
    assert (await sh(runtime, "cat /tmp/note"))[1] == b"here\n"


@pytest.fixture(
    params=[
        pytest.param("docker", marks=pytest.mark.docker),
        pytest.param("firecracker", marks=pytest.mark.kvm),
    ]
)
def from_image(request, tmp_path):
    """Makes a template on the runtime under test from the lines of a Dockerfile after
    `FROM hostbox-template-base`, and gives the runtime and an instance on it."""
    run = request.getfixturevalue(f"{request.param}_runtimes")

    def made(*lines):
        dockerfile = tmp_path / "Dockerfile"
        dockerfile.write_text("\n".join(["FROM hostbox-template-base", *lines, ""]))
        runtime, (template_id, digest) = run(), run.template(dockerfile)
        chosen = replace(spec(runtime), template_id=template_id, template_digest=digest)
        return runtime, chosen

    return made


@contract
async def test_a_templates_egress_hosts_are_its_images_label(from_image):
    hosts = """'["a.example", "b.example"]'"""
    runtime, chosen = from_image(f"LABEL hostbox.egress_hosts={hosts}")
    found = {t.id: t for t in await runtime.list_templates()}
    assert found[chosen.template_id].digest == chosen.template_digest
    assert found[chosen.template_id].egress_hosts == ("a.example", "b.example")
    assert found["base"].egress_hosts == ()


@contract
async def test_each_path_the_image_declares_is_a_bounded_tmpfs(from_image):
    runtime, chosen = from_image("VOLUME /spill /var/cache/spill")
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(chosen)
    for path in ("/spill", "/var/cache/spill"):
        line = f"touch {path}/x && stat -c %a {path} && grep ' {path} ' /proc/mounts"
        status, out, err = await sh(runtime, line)
        assert status.exit_code == 0, err
        mode, mounted = out.decode().splitlines()
        assert mode == "1777"
        assert mounted.startswith(f"tmpfs {path} tmpfs rw,nosuid,nodev,noexec,")
        assert ",size=65536k,nr_inodes=4096" in mounted


LINKED = (
    "it declares VOLUME {0}, and {1} is a link to {2} in the image, which the guest "
    "agent would not mount through, so this is not a template: declare the folder the "
    "link names"
)


@pytest.mark.parametrize(("lines", "link"), [
    (["VOLUME /spill /var/cache/spill"], None),
    (["RUN ln -s data /spill", "VOLUME /spill"], ("/spill", "/spill", "data")),
    (["RUN mkdir /a && ln -s /data /a/spill", "VOLUME /a/spill"],
     ("/a/spill", "/a/spill", "/data")),
    (["RUN ln -s /data /a", "VOLUME /a/spill"], ("/a/spill", "/a", "/data")),
])  # fmt: skip
@contract
async def test_data_is_the_disk_on_any_template_a_build_takes(from_image, lines, link):
    if link:
        with pytest.raises(Refused) as said:
            from_image(*lines)
        assert str(said.value) == LINKED.format(*link)
        return
    runtime, chosen = from_image(*lines)
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(chosen)
    await sh(runtime, "echo kept > /data/kept")
    await runtime.destroy_instance("i-a")
    await runtime.ensure_instance(replace(chosen, instance_id="i-b"))
    line = "cat /data/kept; awk '$2 == \"/data\" {print $3}' /proc/mounts"
    kept, *mounted = (await sh(runtime, line, "i-b"))[1].decode().splitlines()
    assert kept == "kept" and "tmpfs" not in mounted, mounted


@pytest.fixture
def own_home(from_image):
    """A template whose image names its own home and stop signal."""
    return from_image("ENV HOME=/opt/x", "STOPSIGNAL SIGINT")


@contract
async def test_home_is_hostboxs_whatever_the_image_says(own_home):
    runtime, chosen = own_home
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(chosen)
    for user, home in (("agent", b"/data/home\n"), ("desktop", b"/data/desktop\n"),
                       ("init", b"/\n")):  # fmt: skip
        assert await printed(runtime, "HOME", user=user) == home
        sent = {"HOME": "/sent"}
        assert await printed(runtime, "HOME", user=user, env=sent) == b"/sent\n"


@contract
async def test_a_stop_is_sigterm_whatever_the_image_says(own_home):
    runtime, chosen = own_home
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(chosen)
    await arm_term_trap(runtime)
    began = time.monotonic()
    await runtime.destroy_instance("i-a", grace_seconds=10)
    assert time.monotonic() - began < 5  # process 1 ends on SIGTERM, not at the kill
    await runtime.ensure_instance(replace(chosen, instance_id="i-b"))
    assert (await sh(runtime, "cat /data/term", "i-b"))[0].exit_code == 0


@pytest.fixture
def image_env(from_image):
    """A template whose image sets an `ENV`."""
    return from_image(
        "RUN mkdir /opt/image /opt/locked && printf '#!/bin/sh\\necho tool\\n' > /tool"
        " && install -m 755 /tool /opt/image && install -m 700 /tool /opt/locked",
        'ENV FOO=bar BAZ="a b=c" PATH=/opt/locked:/opt/image:$PATH',
    )


async def printed(runtime, name, **fields):
    status, out, _ = await sh(runtime, "", **({"argv": ["printenv", name]} | fields))
    return out if status.exit_code == 0 else None


@contract
async def test_every_exec_gets_the_images_env_under_its_own(image_env):
    runtime, chosen = image_env
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(chosen)

    for user in ("agent", "desktop", "init"):
        assert await printed(runtime, "FOO", user=user) == b"bar\n"
        assert await printed(runtime, "BAZ", user=user) == b"a b=c\n"
        assert (await printed(runtime, "PATH", user=user)).startswith(b"/opt/locked:")
    assert await printed(runtime, "FOO", env={"FOO": "exec"}) == b"exec\n"
    assert await printed(runtime, "NOT_SET") is None

    async def ran(argv, **fields):
        status, out, _ = await sh(runtime, "", argv=argv, **fields)
        return status.exit_code, out

    for argv in (["tool"], ["bash", "-lc", "tool"]):
        for user in ("agent", "desktop", "init"):
            assert await ran(argv, user=user) == (0, b"tool\n")
        assert await ran(argv, env={"PATH": "/usr/bin:/bin"}) == (127, b"")
        assert await ran(argv, env={"PATH": "/opt/locked:/usr/bin"}) == (126, b"")
    shell = ["bash", "-lc", 'echo "$PATH"']
    assert await ran(shell, env={"PATH": "/sent:/usr/bin"}) == (0, b"/sent:/usr/bin\n")
    await sh(runtime, "cp /opt/image/tool /data/here")
    for path in ("/usr/bin:.", ":/usr/bin"):
        assert await ran(["here"], env={"PATH": path}) == (0, b"tool\n")
    assert await ran(["./here"], cwd="/data") == (0, b"tool\n")


@pytest.mark.parametrize(
    ("argv", "line", "exit_code", "stdout"),
    [
        (["cat", "/data/count"], "cat /data/count", 0, b"1\n"),
        (["cat", "count"], "cat count", 0, b"1\n"),
        (["cat", "/data/two words"], "cat '/data/two words'", 0, b"2\n"),
        (["cat", "/data/missing"], "cat /data/missing", 1, b""),
        (["echo", "a", "b"], "echo a b", 0, b"a b\n"),
        (["pwd"], "pwd", 0, b"/data\n"),
        (["no-such-command"], "no-such-command", 127, b""),
        (["-no-such-command"], "'-no-such-command'", 127, b""),
    ],
)
@contract
async def test_argv_and_its_shell_line_behave_the_same(
    runtime, argv, line, exit_code, stdout
):
    await launch(runtime)
    await sh(runtime, "echo 1 > /data/count")
    await sh(runtime, "echo 2 > '/data/two words'")
    for words in (argv, ["bash", "-lc", line]):
        status, out, _ = await sh(runtime, "", argv=words)
        assert (status.exit_code, out) == (exit_code, stdout)


@contract
async def test_a_word_outside_a_shell_is_only_a_word(runtime):
    await launch(runtime)
    words = ["echo", "kept", ">", "/data/kept"]
    assert (await sh(runtime, "", argv=words))[1] == b"kept > /data/kept\n"
    assert (await sh(runtime, "cat /data/kept"))[0].exit_code == 1
    assert (await sh(runtime, "", argv=["cat", COUNTER]))[0].exit_code == 1


@pytest.mark.parametrize("line", ["echo 'open", 'echo "open', "cat /data/x |"])
@contract
async def test_a_shell_syntax_error_is_an_exit_status(runtime, line):
    await launch(runtime)
    status, _, stderr = await sh(runtime, line)
    assert status.exit_code == 2
    assert stderr


@contract
async def test_a_bad_size_is_an_exit_status(runtime):
    await launch(runtime)
    assert (await sh(runtime, "fallocate -l lots /data/x"))[0].exit_code != 0


@contract
async def test_exec_past_its_timeout_exits_124(runtime):
    await launch(runtime)
    handle = await runtime.exec("i-a", replace(guest(COUNTER), timeout_seconds=1))
    status = await handle.wait()
    assert (status.exit_code, status.timed_out) == (124, True)
    assert await counts(runtime, 0) == await counts(runtime, 0)


def what_was_read(chunks, status):
    stdout = b"".join(data for name, data in chunks if name == "stdout")
    stderr = b"".join(data for name, data in chunks if name == "stderr")
    return (
        f"{len(chunks)} chunks, stdout {len(stdout)} bytes ending {stdout[-16:]!r}, "
        f"stderr {len(stderr)} bytes ending {stderr[-200:]!r}, {status}"
    )


async def held_past_the_deadline(runtime, line, deadline, past):
    """Runs line, which writes JUST_OVER_THE_HOLD and then /data/written, with a
    reader that takes one chunk and waits: for the guest to say it has written
    everything, then until `past` seconds after the exec. Only the write is
    timed, by the runtime's `deadline`."""
    await launch(runtime)
    clock = asyncio.get_running_loop().time
    begun = clock()
    handle = await runtime.exec("i-a", replace(guest(line), timeout_seconds=deadline))
    output = handle.output()
    first = await anext(output, None)
    assert first, "the command wrote nothing before its deadline"
    chunks, status, written = [first], None, None
    try:
        await appears(runtime, "/data/written")
        written = round(clock() - begun, 2)
        await asyncio.sleep(begun + past - clock())
        async for chunk in output:
            chunks.append(chunk)
        status = await handle.wait()
    finally:
        read = f"{what_was_read(chunks, status)}, written at {written} s"
        print(read)
    return sum(len(data) for _, data in chunks), status, read


@contract
async def test_a_slow_reader_keeps_a_finished_command_whole(runtime, deadline):
    past = deadline + firecracker.FLUSH_SECONDS + 0.1
    got, status, read = await held_past_the_deadline(
        runtime, fake.WRITES_THEN_EXITS, deadline, past
    )
    assert got == 2**20 + 2**16, read
    assert (status.exit_code, status.timed_out, status.truncated) == (0, False, False)


@contract
async def test_a_reader_behind_a_killed_command_gets_what_it_wrote(runtime, deadline):
    got, status, read = await held_past_the_deadline(
        runtime, fake.WRITES_THEN_HANGS, deadline, deadline + 0.5
    )
    assert got == 2**20 + 2**16, read
    assert (status.exit_code, status.timed_out, status.truncated) == (124, True, False)


@contract
async def test_a_stopped_reader_does_not_stop_the_deadline(runtime, deadline):
    await launch(runtime)
    begun = asyncio.get_running_loop().time()
    flood = replace(guest(fake.FLOOD), timeout_seconds=deadline)
    handle = await runtime.exec("i-a", flood)
    output = handle.output()
    assert await anext(output, None), "the flood wrote nothing before its deadline"
    await asyncio.sleep(begun + deadline + 0.5 - asyncio.get_running_loop().time())
    [_ async for _ in output]
    status = await handle.wait()
    assert (status.exit_code, status.timed_out) == (124, True)


@contract
async def test_destroy_is_final(runtime):
    await launch(runtime)
    await runtime.destroy_instance("i-a")
    assert await instance_ids(runtime) == []


@contract
async def test_a_process_ends_with_a_kill_or_with_its_instance(runtime):
    await launch(runtime)
    assert (await sh(runtime, "no-such-command"))[0].exit_code == 127
    killed = await runtime.exec("i-a", guest(COUNTER))
    await killed.kill()
    assert (await killed.wait()).signal == 9
    assert await counts(runtime, 0) == await counts(runtime, 0)

    destroyed = await runtime.exec("i-a", guest(COUNTER))
    await runtime.destroy_instance("i-a")
    assert (await destroyed.wait()).signal == 9

    await launch(runtime)
    lost = await runtime.exec("i-a", guest(COUNTER))
    runtime.lose_every_instance()
    assert (await lost.wait()).signal == 9
    assert await disk_ids(runtime) == ["m-a"]


async def hidden_sizes(runtime):
    return [len((await sh(runtime, f"cat {path}"))[1]) for path in fake.HIDDEN_FILES]


@contract
async def test_a_kill_ends_the_commands_group_whatever_their_environment(runtime):
    await launch(runtime)
    killed = await runtime.exec("i-a", guest(fake.HIDDEN))
    for path in fake.HIDDEN_FILES:
        await appears(runtime, path)
    await killed.kill()
    assert (await killed.wait()).signal == 9
    ended = await hidden_sizes(runtime)
    await asyncio.sleep(0.5)
    assert await hidden_sizes(runtime) == ended


@contract
async def test_foreign_objects_are_listed_and_untouched(make_runtime):
    ours, theirs = make_runtime(), make_runtime("theirs")
    await launch(ours, "i-ours", "m-ours")
    await launch(theirs, "i-theirs", "m-theirs")
    kinds = {"disk", "instance"}
    if theirs.capabilities().suspend:
        await theirs.suspend_instance("i-theirs")
        kinds.add("image")

    assert await disk_ids(ours) == ["m-ours"]
    assert await instance_ids(ours) == ["i-ours"]
    assert await ours.list_images() == []
    foreign = await ours.list_foreign()
    foreign = [f for f in foreign if f.install_id == theirs.install_id]
    assert {f.kind for f in foreign} == set(kinds)
    assert all("theirs" in f.name for f in foreign)

    await ours.remove_disk("m-theirs")
    await ours.remove_image("m-theirs")
    await ours.destroy_instance("i-theirs")
    assert await disk_ids(theirs) == ["m-theirs"]
    assert await instance_ids(theirs) == ["i-theirs"]
    assert len(await theirs.list_images()) == ("image" in kinds)
    with pytest.raises(base.RuntimeUnavailable):
        await sh(ours, "true", "i-theirs")


async def assert_refused(ours, machine):
    with pytest.raises(base.DiskBusy):
        await ours.ensure_disk(machine, 1, None)
    with pytest.raises(base.DiskBusy):
        await ours.ensure_instance(spec(ours, "i-ours", machine))


@contract
async def test_a_foreign_disk_or_image_is_refused_not_overwritten(make_runtime):
    ours, theirs = make_runtime(), make_runtime("theirs")
    await theirs.ensure_disk("m-shared", 1, None)
    await assert_refused(ours, "m-shared")
    if not theirs.capabilities().suspend:
        return

    await launch(theirs, "i-theirs", "m-shared")
    await theirs.suspend_instance("i-theirs")
    await theirs.destroy_instance("i-theirs")
    await theirs.remove_disk("m-shared")
    await assert_refused(ours, "m-shared")

    await theirs.ensure_disk("m-shared", 1, None)
    restore = replace(spec(theirs, "i-theirs", "m-shared"), restore=True)
    assert (await theirs.ensure_instance(restore)).phase == "ready"


@contract
async def test_a_foreign_snapshot_is_refused_not_overwritten(make_runtime):
    ours, theirs = make_runtime(), make_runtime("theirs")
    await theirs.ensure_disk("m-theirs", 1, None)
    await once(theirs, "m-theirs", "echo theirs > /data/file")
    size = await theirs.save_snapshot("m-theirs", "sn-shared")
    await ours.ensure_disk("m-ours", 1, None)
    await once(ours, "m-ours", "echo ours > /data/file")

    with pytest.raises(base.DiskBusy):
        await ours.save_snapshot("m-ours", "sn-shared")

    assert await ours.list_snapshots() == []
    assert await theirs.list_snapshots() == [base.SnapshotInfo("sn-shared", size)]
    await theirs.ensure_disk("m-check", 1, "sn-shared")
    assert await once(theirs, "m-check", "cat /data/file") == b"theirs"


@contract
async def test_a_foreign_install_cannot_advance_an_instance(make_runtime):
    ours, theirs = make_runtime(), make_runtime("theirs")
    await launch(theirs)
    with pytest.raises(base.DiskBusy):
        await ours.ensure_instance(spec(ours))
    assert [s.phase for s in await theirs.list_instances()] == ["ready"]
    if not theirs.capabilities().suspend:
        return

    await theirs.suspend_instance("i-a")
    await theirs.destroy_instance("i-a")
    theirs.faults.stop_restore = "load"
    with pytest.raises(Crashed):
        await theirs.ensure_instance(replace(spec(theirs), restore=True))

    with pytest.raises(base.DiskBusy):
        await ours.ensure_instance(replace(spec(ours), restore=True))
    await ours.ensure_disk("m-ours", 1, None)
    with suppress(base.DiskBusy):
        await ours.ensure_instance(spec(ours, "i-a", "m-ours"))
    assert [s.phase for s in await theirs.list_instances()] == ["starting"]
    assert [image.machine_id for image in await theirs.list_images()] == ["m-a"]
