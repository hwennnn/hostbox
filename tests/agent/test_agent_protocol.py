import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, suppress
from functools import wraps
from pathlib import Path
from types import SimpleNamespace

import pytest

from hostbox.runtime import agent_client as wire
from hostbox.runtime.base import ExitStatus, RuntimeUnavailable, TcpPort, UnixSocket

ROOT = Path(__file__).parents[2]
SH = ("sh", "-c")
PROBE = """
import json, socket, subprocess, time
from hostbox.runtime.agent_client import EXEC, STDIN, frame
subprocess.Popen(["/agent/hostbox-agent", "/tmp/a"])
time.sleep(1)
for user in ("agent", "init", "desktop"):
    request = {"argv": ["id"], "user": user, "timeout_seconds": 5}
    agent = socket.socket(socket.AF_UNIX)
    agent.connect("/tmp/a")
    agent.sendall(frame(EXEC, json.dumps(request).encode()) + frame(STDIN))
    print(agent.makefile("rb").read())
"""
GUEST = """
import asyncio, glob, json, os, signal, socket
from hostbox.runtime import agent_client as wire
from hostbox.runtime.base import RuntimeUnavailable, UnixSocket

async def vsock():
    for _ in range(50):
        agent = socket.socket(socket.AF_VSOCK)
        try:
            agent.connect((1, 52))
            return await asyncio.open_connection(sock=agent)
        except OSError:
            agent.close()
            await asyncio.sleep(0.1)
    raise TimeoutError

def servers():
    stats = [open(path).read() for path in glob.glob("/proc/[0-9]*/stat")]
    return [int(stat.split()[0]) for stat in stats if stat.split()[3] == "1"
            and os.readlink(f"/proc/{stat.split()[0]}/exe") == "/agent/hostbox-agent"]

async def main():
    stats = await wire.stats(await vsock())
    assert os.readlink("/proc/1/exe") == "/agent/hostbox-agent"
    assert [os.readlink(f"/proc/1/fd/{fd}") for fd in range(3)] == ["/"] * 3
    mounts = {line.split()[1]: line.split()[2] for line in open("/proc/mounts")}
    assert [mounts[path] for path in ("/proc", "/sys", "/dev", "/dev/shm", "/tmp")] == [
        "proc", "sysfs", "devtmpfs", "tmpfs", "tmpfs"]
    assert stats.mem_limit_bytes > stats.mem_bytes > 0 and stats.cpu_seconds > 0
    assert stats.pids > 1 and stats.disk_used_bytes is not None
    await asyncio.start_unix_server(lambda reader, writer: writer.close(), "/tmp/s")
    os.chown("/tmp/s", 1000, 1000)
    os.chmod("/tmp/s", 0o600)
    opens = [wire.open_stream(await vsock(), UnixSocket("/tmp/s", user))
             for user in ("agent", "desktop")]
    agent, desktop = await asyncio.gather(*opens, return_exceptions=True)
    assert isinstance(agent, tuple) and isinstance(desktop, RuntimeUnavailable)
    reader, writer = await vsock()
    argv = ["sh", "-c", "sleep 0.2 & exit 7"]
    body = {"argv": argv, "user": "agent", "timeout_seconds": 5}
    writer.write(wire.frame(wire.EXEC, json.dumps(body).encode()))
    assert b"\\x12\\0\\0\\0\\x03\\x07\\0\\0" in await reader.read()
    reader, writer = await vsock()
    body["argv"] = ["sh", "-c", "ls -l /proc/$$/fd"]
    writer.write(wire.frame(wire.EXEC, json.dumps(body).encode()))
    fds = await reader.read()
    assert b"pipe:" in fds and b"socket:" not in fds, fds
    await asyncio.sleep(0.6)
    stats = [open(path).read() for path in glob.glob("/proc/[0-9]*/stat")]
    assert not [stat for stat in stats if ") Z " in stat], stats
    [server] = servers()
    os.kill(server, signal.SIGKILL)
    while os.path.exists(f"/proc/{server}"):
        await asyncio.sleep(0.01)
    agent = socket.socket(socket.AF_VSOCK)
    agent.connect((1, 52))
    await wire.stats(await asyncio.open_connection(sock=agent))
    assert servers() not in ([], [server])
    print("guest ok")

asyncio.run(main())
"""
NO_CONSOLE = """
mount -t tmpfs none /dev
exec env -i /agent/hostbox-agent nomodule "$@" <&- >&- 2>&-
"""
LOOPBACK = "--test-accept-vsock-loopback"
ATTACK = """
import json, os, socket, time
from hostbox.runtime.agent_client import EXEC, STDIN, frame

def attack():
    for _ in range(50):
        agent = socket.socket(socket.AF_VSOCK)
        try:
            agent.connect((1, 52))
            break
        except OSError:
            agent.close()
            time.sleep(0.1)
    else:
        raise TimeoutError
    request = {"argv": ["id"], "user": "init", "timeout_seconds": 5}
    try:
        agent.sendall(frame(EXEC, json.dumps(request).encode()) + frame(STDIN))
        return agent.makefile("rb").read()
    except OSError:
        return b""

os.setgroups([])
os.setgid(1000)
os.setuid(1000)
print(attack(), attack())
"""


def go_env(**env):
    if shutil.which("go") is None:
        pytest.fail("go is not on PATH: install the version named in agent/go.mod")
    cache = f"{tempfile.gettempdir()}/hostbox-go-cache"
    return os.environ | {"CGO_ENABLED": "0", "GOCACHE": cache} | env


def go(*args, **env):
    command = ["go", *args]
    return subprocess.check_output(command, cwd=ROOT / "agent", env=go_env(**env))


def guest_agent(path, **env):
    command = ["make", "agent", f"AGENT_OUT={path}"]
    subprocess.check_call(command, cwd=ROOT, env=go_env(**env))


def accepting(path, process):
    """Go makes the socket file at bind, before listen: a connect between is refused."""
    while True:
        assert process.poll() is None
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                return probe.connect(path)
            except (FileNotFoundError, ConnectionRefusedError):
                time.sleep(0.005)


@pytest.fixture
def agent():
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        go("build", "-o", f"{directory}/hostbox-agent", ".")
        path = f"{directory}/a"
        with subprocess.Popen([f"{directory}/hostbox-agent", path]) as process:
            accepting(path, process)
            yield path
            process.kill()


def run(test):
    @wraps(test)
    def run_test(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 10))

    return run_test


async def start(agent, *argv, timeout_seconds=9, env=None):
    reader, writer = await asyncio.open_unix_connection(agent)
    request = {"argv": argv, "cwd": "/", "env": env or {}, "user": "agent"}
    body = json.dumps(request | {"timeout_seconds": timeout_seconds}).encode()
    writer.write(wire.frame(wire.EXEC, body))
    return reader, writer


async def exit_status(reader):
    while True:
        kind, payload = await wire.read_frame(reader)
        if kind == wire.EXIT:
            return wire.parse_exit(payload)


async def dies_within(seconds, pid):
    for _ in range(seconds * 100):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.01)
    return False


@pytest.mark.parametrize("arch", ["amd64", "arm64"])
def test_agent_is_a_static_linux_binary_entered_at_its_fd_repair(tmp_path, arch):
    output = tmp_path / "guest agent"
    guest_agent(output, GOARCH=arch)
    binary = output.read_bytes()
    assert b"/ld-linux" not in binary
    assert b"CGO_ENABLED=0" in go("version", "-m", output)
    entry = int.from_bytes(binary[24:32], "little")
    assert f"{entry:x} T main.entry" in go("tool", "nm", output).decode()


def test_mount_plan():
    go("test", ".")


@run
async def test_exec_streams_stdout_and_stderr_in_order(agent):
    line = "echo one; read x; echo two >&2; read x; echo three"
    reader, writer = await start(agent, *SH, line)
    seen = []
    for _ in range(3):
        seen.append(await wire.read_frame(reader))
        writer.write(wire.frame(wire.STDIN, b"\n"))
    assert seen == [(16, b"one\n"), (17, b"two\n"), (16, b"three\n")]
    assert await exit_status(reader) == ExitStatus(0, None, False, False)


@run
async def test_end_of_stdin_and_a_failed_start_are_reported(agent):
    reader, writer = await start(agent, *SH, "cat; exit 3")
    writer.write(wire.frame(wire.STDIN, b"typed") + wire.frame(wire.STDIN))
    assert await wire.read_frame(reader) == (wire.STDOUT, b"typed")
    assert await exit_status(reader) == ExitStatus(3, None, False, False)
    reader, writer = await start(agent, "/no/such")
    assert b"/no/such" in (await wire.read_frame(reader))[1]
    assert (await exit_status(reader)).exit_code == 127


@run
async def test_a_bare_name_on_another_path_is_found_by_bash_as_the_kernel_does(
    agent, tmp_path
):
    for folder, said in (("real/bin", "intended"), ("bin", "wrong")):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "tool").write_text(f"#!/bin/sh\necho {said}\n")
        (tmp_path / folder / "tool").chmod(0o755)
    (tmp_path / "real/sub").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real/sub")
    env = {"PATH": f"{tmp_path}/link/../bin:/usr/bin:/bin"}
    reader, _ = await start(agent, "tool", env=env)
    assert await wire.read_frame(reader) == (wire.STDOUT, b"intended\n")
    reader, _ = await start(agent, "no-such-tool", env=env)
    assert b"no-such-tool: not found" in (await wire.read_frame(reader))[1]
    assert (await exit_status(reader)).exit_code == 127
    reader, _ = await start(agent, *SH, "kill -9 $$", env=env)  # bash is gone
    assert await exit_status(reader) == ExitStatus(137, 9, False, False)


@run
async def test_kill_reaches_the_process_group(agent):
    reader, writer = await start(agent, *SH, "sleep 60 & echo $!; wait")
    child = int((await wire.read_frame(reader))[1])
    writer.write(wire.frame(wire.KILL))
    assert await exit_status(reader) == ExitStatus(137, 9, False, False)
    reader, writer = await start(agent, *SH, f"while kill -0 {child}; do :; done")
    assert await exit_status(reader) == ExitStatus(0, None, False, False)


@run
async def test_kill_reaches_a_child_the_parent_left_behind(agent):
    reader, writer = await start(agent, *SH, "sleep 20 & echo $$ $!")
    parent, child = map(int, (await wire.read_frame(reader))[1].split())
    assert await dies_within(5, parent)
    writer.write(wire.frame(wire.KILL))
    assert await exit_status(reader) == ExitStatus(0, None, False, False)
    assert await dies_within(5, child)


@run
async def test_lost_connection_leaves_the_process_and_stdin_to_its_timeout(agent):
    line = f"echo $$; exec cat > {agent}.typed"
    reader, writer = await start(agent, *SH, line, timeout_seconds=3)
    pid = int((await wire.read_frame(reader))[1])
    writer.write(wire.frame(wire.STDIN, b"typed"))
    await writer.drain()
    writer.close()
    assert not await dies_within(1, pid)
    assert await dies_within(6, pid)
    assert Path(f"{agent}.typed").read_bytes() == b"typed"



async def kill_token(agent, token):
    return await wire.kill_token(await asyncio.open_unix_connection(agent), token)


@run
async def test_kill_token_ends_the_group_of_a_command_its_connection_left(agent):
    line = "sleep 60 & echo $! $$; exec env -i sleep 61"
    reader, writer = await start(agent, *SH, line, env={"HOSTBOX_EXEC": "ex_left"})
    child, command = map(int, (await wire.read_frame(reader))[1].split())
    writer.close()
    assert not await dies_within(1, command)
    killed = await kill_token(agent, "ex_left")
    assert killed == ExitStatus(137, 9, False, False)
    assert await dies_within(1, command) and await dies_within(1, child)
    assert [await kill_token(agent, t) for t in ("ex_left", "ex_other")] == [None] * 2
    reader, writer = await asyncio.open_unix_connection(agent)
    writer.write(wire.frame(wire.KILL_TOKEN))
    assert await reader.read() == b""

@run
async def test_kill_token_misses_no_command_that_is_still_starting(agent):
    """An exec a dead hostboxd had just sent may not have started when its kill
    comes: it is killed as it starts, or is never started."""
    env, pids = ["env", "-i", "sh", "-c", "echo $$; exec sleep 60"], []
    for n in range(40):
        reader, writer = await start(agent, *env, env={"HOSTBOX_EXEC": f"ex_{n}"})
        first = asyncio.ensure_future(wire.read_frame(reader))
        killed = await kill_token(agent, f"ex_{n}")
        kind, said = await first
        pids += [int(said)] if kind == wire.STDOUT else []
        assert killed in (None, ExitStatus(137, 9, False, False))
        writer.close()
    assert all([await dies_within(1, pid) for pid in pids])


@run
async def test_timeout_is_reported(agent):
    reader, writer = await start(agent, "sleep", "60", timeout_seconds=1)
    assert await exit_status(reader) == ExitStatus(124, None, True, False)


@run
async def test_a_reader_slower_than_the_exit_gets_every_byte(agent):
    sizes = range(2**15, 2**21, 2**15)
    lines = [f"head -c {size} /dev/zero; exit 7" for size in sizes]
    started = [await start(agent, *SH, line) for line in lines]
    await asyncio.sleep(0.5)
    for size, (reader, _) in zip(sizes, started, strict=True):
        got = 0
        while (frame := await wire.read_frame(reader))[0] != wire.EXIT:
            got += len(frame[1])
        assert (got, wire.parse_exit(frame[1]).exit_code) == (size, 7)


@run
async def test_a_background_writer_does_not_hold_the_exit_back(agent):
    reader, _ = await start(agent, *SH, "yes & echo $! >&2; exit 3")
    last = {}
    while (frame := await wire.read_frame(reader))[0] != wire.EXIT:
        last[frame[0]] = frame[1]
    with suppress(ProcessLookupError):  # the session's end may have reaped it
        os.kill(int(last[wire.STDERR]), 9)
    assert wire.parse_exit(frame[1]).exit_code == 3


@run
async def test_a_silent_background_process_does_not_hold_the_exit_back(agent):
    reader, _ = await start(agent, *SH, "sleep 8 & exit 3")
    assert (await asyncio.wait_for(exit_status(reader), 1)).exit_code == 3


@run
async def test_stdin_racing_the_exit_does_not_lose_the_exit_frame(agent):
    for _ in range(100):
        reader, writer = await start(agent, "echo", "one")
        await wire.read_frame(reader)
        writer.write(wire.frame(wire.STDIN, b"\n"))
        assert (await exit_status(reader)).exit_code == 0


@run
async def test_kill_is_read_while_a_command_ignores_stdin(agent):
    reader, writer = await start(agent, *SH, "echo ready; sleep 8", timeout_seconds=3)
    await wire.read_frame(reader)
    flood = wire.frame(wire.STDIN, bytes(65536)) + wire.frame(wire.STDIN, b"x") * 300
    writer.write(flood + wire.frame(wire.KILL))
    assert await exit_status(reader) == ExitStatus(137, 9, False, False)


@run
async def test_bad_control_frames_close_the_connection(agent):
    reader, writer = await start(agent, *SH, "echo $$; sleep 8")
    pid = int((await wire.read_frame(reader))[1])
    writer.write(wire.frame(wire.KILL, b"not-empty"))
    assert await reader.read() == b""
    reader, writer = await start(agent, *SH, f"kill -0 {pid} && kill -9 {pid}")
    assert await exit_status(reader) == ExitStatus(0, None, False, False)
    reader, writer = await start(agent, "sleep", "1")
    writer.write(wire.frame(wire.STDIN, bytes(wire.MAX_PAYLOAD)) * 2)
    assert await reader.read() == b""


async def echo(reader, writer):
    writer.write(await reader.read(5))
    writer.close()


@run
async def test_open_stream_reaches_a_port_and_a_socket_or_closes(agent):
    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    await asyncio.start_unix_server(echo, f"{agent}.target")
    port = server.sockets[0].getsockname()[1]
    for target in (TcpPort(port), UnixSocket(f"{agent}.target", "desktop")):
        connection = await asyncio.open_unix_connection(agent)
        reader, writer = await wire.open_stream(connection, target)
        writer.write(b"hello")
        assert await reader.read() == b"hello"
    bad = {}, {"port": 0}, {"port": 65536}, {"port": "1"}, {"path": "a", "user": "init"}
    missing = {"path": f"{agent}.none", "user": "agent"}
    for request in (*bad, {"path": "/a", "user": "root"}, missing):
        reader, writer = await asyncio.open_unix_connection(agent)
        writer.write(wire.frame(wire.OPEN_STREAM, json.dumps(request).encode()))
        assert await reader.read() == b""


@contextmanager
def process_1(directory, *args):
    guest_agent(directory / "hostbox-agent")
    command = ["docker", "run", "-d", "--rm", "--privileged", "--tmpfs", "/data"]
    command += ["--label", "hostbox.test=agent", "-v", f"{directory}:/agent:ro"]
    command += ["-v", f"{ROOT / 'hostbox'}:/src/hostbox:ro", "-e", "PYTHONPATH=/src"]
    command += ["python:3.13-slim", "sh", "-c", NO_CONSOLE, "sh", *args]
    name = subprocess.check_output(command, text=True).strip()
    try:
        yield ["docker", "exec", "-e", "PYTHONPATH=/src", name, "python", "-c"]
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@pytest.mark.docker
def test_process_1_with_no_console_mounts_serves_reaps_and_restarts(tmp_path):
    with process_1(tmp_path, LOOPBACK) as python:
        assert "guest ok" in subprocess.check_output([*python, GUEST], text=True)


@pytest.mark.docker
def test_guest_process_cannot_use_the_agent_over_vsock_loopback(tmp_path):
    with process_1(tmp_path) as python:
        output = subprocess.check_output([*python, ATTACK], text=True)
    assert output.strip() == "b'' b''"


@pytest.mark.docker
def test_guest_process_runs_as_another_user_when_loopback_is_accepted(tmp_path):
    with process_1(tmp_path, LOOPBACK) as python:
        output = subprocess.check_output([*python, ATTACK], text=True)
    assert output.count("uid=1001") == 2


@pytest.mark.docker
def test_exec_runs_as_the_requested_user(tmp_path):
    go("build", "-o", tmp_path / "hostbox-agent", ".", GOOS="linux")
    command = ["docker", "run", "--rm", "--label", "hostbox.test=agent"]
    command += [
        "-v",
        f"{tmp_path}:/agent:ro",
        "-v",
        f"{ROOT / 'hostbox'}:/src/hostbox:ro",
    ]
    command += ["-e", "PYTHONPATH=/src", "python:3.13-slim", "python", "-c", PROBE]
    lines = subprocess.check_output(command, text=True).splitlines()
    for line, uid in zip(lines, (1000, 1001, 1002), strict=True):
        assert f"uid={uid} gid={uid} groups={uid}\\n" in line


@run
async def test_malformed_frame_closes_the_connection(agent):
    bad = b"\x01\xff\xff\xff\xff", wire.frame(99), wire.frame(1, b"{}"), wire.frame(6)
    short, long = wire.frame(7, bytes(63)), wire.frame(7, bytes(65))
    for sent in (*bad, wire.frame(6, bytes(7)), wire.frame(6, bytes(8)), short, long):
        reader, writer = await asyncio.open_unix_connection(agent)
        writer.write(sent)
        assert await reader.read() == b""
    reader, writer = await start(agent, "echo", "still here")
    assert await wire.read_frame(reader) == (wire.STDOUT, b"still here\n")


@run
async def test_an_agent_that_may_not_set_the_clock_answers_with_its_own(agent):
    guest = await wire.set_clock(await asyncio.open_unix_connection(agent))
    assert guest is None or abs(guest - time.time_ns()) < 5e9


@run
async def test_an_agent_that_may_not_reseed_answers_with_the_kernels_refusal(agent):
    connection = await asyncio.open_unix_connection(agent)
    if os.geteuid() == 0 and sys.platform == "linux":
        assert await wire.reseed(connection) is None
    else:
        with pytest.raises(RuntimeUnavailable, match="the guest's kernel refused it"):
            await wire.reseed(connection)


@run
async def test_hostile_bytes_are_typed_errors():
    over = b"\x10" + (wire.MAX_PAYLOAD + 1).to_bytes(4)
    cut = wire.frame(16, b"cut")[:-1]
    for sent in (b"", b"\x10", over, cut, wire.frame(7), wire.frame(20, bytes(40))):
        reader = asyncio.StreamReader()
        reader.feed_data(sent)
        reader.feed_eof()
        with pytest.raises(RuntimeUnavailable):
            await wire.read_frame(reader)
    for payload in (b"\0\0", b"\0\0\0\0", b"\0\x41\0", b"\0\0\x04"):
        with pytest.raises(RuntimeUnavailable):
            wire.parse_exit(payload)
    for payload in (b"", bytes(39), bytes(41), b"\xff" * 40):
        with pytest.raises(RuntimeUnavailable):
            wire.parse_stats(payload)


@run
async def test_hostile_replies_to_a_call_are_typed_errors():
    replies = wire.frame(19, b"x"), wire.frame(21, b"x"), wire.frame(22, b"xx")
    for sent in (b"", wire.frame(16), wire.frame(20, bytes(40)), *replies):
        reader = asyncio.StreamReader()
        reader.feed_data(sent)
        guest = reader, SimpleNamespace(write=len)
        with pytest.raises(RuntimeUnavailable):
            await wire.open_stream(guest, TcpPort(80), 0.01)
        with pytest.raises(RuntimeUnavailable):
            await wire.stats(guest, 0.01)
        with pytest.raises(RuntimeUnavailable):
            await wire.set_clock(guest, 0.01)
        with pytest.raises(RuntimeUnavailable):
            await wire.reseed(guest, 0.01)
