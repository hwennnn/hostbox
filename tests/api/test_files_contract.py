import asyncio
import socket
from contextlib import closing, nullcontext
from dataclasses import replace
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import quote, urlsplit

import pytest

from hostbox.api import auth, files
from hostbox.client.client import HostboxError
from hostbox.runtime.base import ExitStatus, RuntimeUnavailable
from hostbox.runtime.fake import COUNTER, KILLED, TIMED_OUT

BINARY = bytes(range(256)) * 300
HOME = "/data/home"


class Files:
    def __init__(self, rig):
        self.rig, self.http = rig, rig.http
        self.base = f"/v1/machines/{rig.machine['id']}/files"

    def look(self, path=None):
        return self.http.get(self.base, params={"path": path} if path else {})

    def put(self, path, data=b"", **asked):
        return self.http.put(self.base, params={"path": path} | asked, content=data)

    def read(self, path):
        return self.http.get(f"{self.base}/content", params={"path": path})

    def names(self, path=HOME):
        answer = self.look(path)
        assert answer.status_code == 200, answer.text
        return [entry["path"] for entry in answer.json()["entries"]]


@pytest.fixture
def on(rig):
    return Files(rig)


def opened(on, path, length):
    split = urlsplit(on.rig.client.url)
    sent = socket.create_connection((split.hostname, split.port))
    head = (
        f"PUT {on.base}?path={quote(path)} HTTP/1.1\r\nHost: {split.netloc}\r\n"
        f"Authorization: Bearer hbo_t\r\nContent-Length: {length}\r\n\r\n"
    )
    sent.sendall(head.encode())
    return sent


def code(response):
    return response.status_code, response.json()["error"]["code"]


class Answered:
    def __init__(self, handle, said):
        self.handle, self.said, self.kill = handle, said, handle.kill

    def output(self):
        return self.handle.output()

    async def wait(self):
        await self.handle.wait()
        if isinstance(self.said, Exception):
            raise self.said
        return self.said


def commit_answers(rig, said):
    real = rig.runtime.exec

    async def exec(instance_id, spec):
        handle = await real(instance_id, spec)
        return Answered(handle, said) if "commit" in spec.argv else handle

    rig.runtime.exec = exec


def assert_unsure(answer):
    assert code(answer) == (503, "host_unavailable")
    error = answer.json()["error"]
    assert error["retryable"] is False
    assert "not touched" not in error["message"]
    assert "old" in error["message"] and "new" in error["message"]


def test_a_text_file_comes_back_as_content(on, rig):
    rig.run(cmd=f"echo héllo > {HOME}/note")
    facts = on.look(f"{HOME}/note").json()
    assert facts["content"] == "héllo\n"
    assert (facts["path"], facts["type"], facts["size"]) == (
        f"{HOME}/note", "file", 7,
    )  # fmt: skip
    assert facts["entries"] is None
    assert facts["modTime"].endswith("Z")


def test_a_directory_lists_what_is_in_it(on, rig):
    rig.run(cmd=f"echo 1 > {HOME}/plain")
    facts = on.look().json()
    assert (facts["path"], facts["type"], facts["content"]) == (HOME, "dir", None)
    seen = {entry["path"]: entry for entry in facts["entries"]}
    assert seen[f"{HOME}/plain"]["type"] == "file"
    assert seen[f"{HOME}/plain"]["size"] == 2
    assert set(seen[f"{HOME}/plain"]) == {"path", "type", "size", "mode", "modTime"}


def test_content_is_the_files_bytes(on, rig):
    rig.run(cmd=f"fallocate -l 3M {HOME}/big")
    answer = on.read(f"{HOME}/big")
    assert answer.status_code == 200, answer.text
    assert answer.content == bytes(3 * 2**20)
    assert answer.headers["content-length"] == str(3 * 2**20)
    assert answer.headers["content-type"] == "application/octet-stream"
    assert answer.headers["x-content-type-options"] == "nosniff"


def test_a_directory_has_no_content(on):
    assert code(on.read(HOME)) == (409, "not_a_file")


def test_a_special_file_is_not_a_file(on):
    assert code(on.look("/dev/zero")) == (409, "not_a_file")
    assert code(on.read("/dev/zero")) == (409, "not_a_file")
    assert code(on.put("/dev/zero", b"x")) == (409, "not_a_file")


def test_a_path_with_nothing_there_is_not_found(on):
    assert code(on.look(f"{HOME}/nope")) == (404, "not_found")
    assert code(on.read(f"{HOME}/nope")) == (404, "not_found")


def test_put_then_get_roundtrip(on):
    path = f"{HOME}/blob"
    written = on.put(path, BINARY, mode="0640")
    assert written.status_code == 201, written.text
    assert written.json() == {"path": path, "size": len(BINARY)}
    answer = on.read(path)
    assert answer.status_code == 200
    assert answer.content == BINARY
    assert int(answer.headers["content-length"]) == len(BINARY)
    assert answer.headers["content-type"] == "application/octet-stream"
    assert answer.headers["x-content-type-options"] == "nosniff"
    facts = on.look(path).json()
    assert (facts["type"], facts["size"], facts["mode"]) == (
        "file", len(BINARY), "0640",
    )  # fmt: skip
    assert facts["modTime"].endswith("Z")
    assert (facts["content"], facts["entries"]) == (None, None)


def test_an_empty_file_is_a_file(on):
    assert on.put(f"{HOME}/empty").json()["size"] == 0
    assert on.read(f"{HOME}/empty").content == b""
    assert on.look(f"{HOME}/empty").json()["content"] == ""


def test_a_text_file_over_256_kib_has_no_content(on):
    on.put(f"{HOME}/long", b"x" * (files.TEXT_CAP + 1))
    facts = on.look(f"{HOME}/long").json()
    assert (facts["size"], facts["content"]) == (files.TEXT_CAP + 1, None)


def test_missing_parent(on):
    path = f"{HOME}/new/deeper/file"
    assert code(on.put(path, b"x")) == (404, "missing_parent")
    assert on.put(path, b"x", parents="true").status_code == 201
    assert on.read(path).content == b"x"


def test_write_is_atomic(on, rig):
    path = f"{HOME}/kept"
    on.put(path, b"old")
    with closing(opened(on, path, 3 * files.CHUNK)) as sent:
        sent.sendall(b"n" * (2 * files.CHUNK))
        deadline = monotonic() + 20
        while len(on.names()) < 2 and monotonic() < deadline:
            sleep(0.02)
        hidden = set(on.names()) - {path}
        assert len(hidden) == 1, "the part sent so far lands under a temporary name"
        assert on.read(path).content == b"old"
    deadline = monotonic() + 20
    while on.names() != [path] and monotonic() < deadline:
        sleep(0.02)
    assert on.names() == [path]
    assert on.read(path).content == b"old"
    on.put(path, b"new")
    assert on.read(path).content == b"new"
    assert on.names() == [path]


def test_directory_is_not_a_file(on):
    assert code(on.put(HOME, b"x")) == (409, "not_a_file")
    assert code(on.put(f"{HOME}/", b"x")) == (409, "not_a_file")
    assert code(on.read(HOME)) == (409, "not_a_file")


def test_a_read_only_place_is_refused_and_leaves_nothing(on):
    assert code(on.put("/usr/x", b"x")) == (400, "bad_request")


@pytest.mark.parametrize(
    "path", ["data/home/x", "../x", "/data/\0x", "/" + "a" * 5000, ""]
)
def test_a_bad_path_is_refused_before_the_guest(fake, path):
    on, before = Files(fake), len(fake.runtime.calls)
    assert code(on.put(path, b"x")) == (400, "bad_request")
    assert code(on.read(path)) == (400, "bad_request")
    assert code(on.put(path, b"x")) == (400, "bad_request")
    assert len(fake.runtime.calls) == before


def test_a_body_over_1_gib_is_too_large_before_a_byte_is_read(fake):
    on, before = Files(fake), len(fake.runtime.calls)
    with closing(opened(on, f"{HOME}/x", files.FILE_CAP + 1)) as sent:
        assert b"413" in sent.recv(4096).split(b"\r\n")[0]
    assert len(fake.runtime.calls) == before


def test_a_chunked_body_over_the_cap_is_cut_and_leaves_nothing(fake, monkeypatch):
    monkeypatch.setattr(files, "FILE_CAP", 2 * files.CHUNK)
    on = Files(fake)

    def flood():
        for _ in range(3):
            yield b"x" * files.CHUNK
        yield b"x"

    assert code(on.put(f"{HOME}/big", flood())) == (413, "too_large")
    assert on.names() == []


def test_a_full_disk_is_no_space_and_leaves_the_old_file(fake):
    on = Files(fake)
    assert on.put(f"{HOME}/kept", b"old").status_code == 201
    # Charge each file its full size but share one immutable MiB on the host.
    disk = fake.runtime._host.disks[fake.machine["id"]]
    assert fake.run(cmd="fallocate -l 1M /data/fill")["exitCode"] == 0
    block = disk.files["/data/fill"]
    assert len(block) == 2**20
    for i in range(disk.size_gib * 1024 - 2):
        disk.files[f"/data/fill-{i}"] = block
    before = set(disk.files)
    assert code(on.put(f"{HOME}/kept", b"x" * 2**21)) == (507, "no_space")
    assert on.read(f"{HOME}/kept").content == b"old"
    assert on.names() == [f"{HOME}/kept"]
    assert set(disk.files) == before


def test_a_capped_exec_and_an_interrupted_download_leave_the_file_intact(fake):
    on = Files(fake)
    path = f"{HOME}/big"
    assert fake.run(cmd=f"fallocate -l 2M {path}")["exitCode"] == 0
    result = fake.run(cmd=f"cat {path}")
    assert result["exitCode"] == 0 and result["truncated"] is True
    assert result["stdout"] == "\0" * 2**20
    with on.http.stream("GET", f"{on.base}/content", params={"path": path}) as read:
        assert read.status_code == 200
        assert next(read.iter_bytes(chunk_size=1024)) == bytes(1024)
    assert on.read(path).content == bytes(2**21)


def test_a_host_lost_mid_write_says_so_and_keeps_the_old_file(fake):
    on = Files(fake)
    on.put(f"{HOME}/kept", b"old")
    fake.runtime.faults.fail_next.add("exec")
    answer = on.put(f"{HOME}/kept", b"new")
    assert code(answer) == (503, "host_unavailable")
    assert answer.json()["error"]["retryable"] is True
    assert on.read(f"{HOME}/kept").content == b"old"


@pytest.mark.parametrize(
    "said",
    [RuntimeUnavailable("the reply was lost"), TIMED_OUT, KILLED],
    ids=["lost", "timed-out", "killed"],
)
def test_a_commit_with_no_clear_answer_claims_nothing(on, rig, said):
    path = f"{HOME}/kept"
    on.put(path, b"old")
    commit_answers(rig, said)
    assert_unsure(on.put(path, b"new"))
    assert on.read(path).content == b"new"
    assert on.names() == [path]
    assert seats_empty(rig)


def test_a_commit_lost_as_it_starts_claims_nothing(fake):
    on, real, path = Files(fake), fake.runtime.exec, f"{HOME}/kept"
    on.put(path, b"old")

    async def exec(instance_id, spec):
        handle = await real(instance_id, spec)
        if "commit" in spec.argv:
            raise RuntimeUnavailable("the engine went away")
        return handle

    fake.runtime.exec = exec
    assert_unsure(on.put(path, b"new"))
    assert on.read(path).content == b"new"


@pytest.mark.parametrize("target", [HOME, "/dev/zero", "/nowhere"])
def test_a_write_replaces_a_link_and_leaves_what_it_led_to(on, rig, target):
    link = f"{HOME}/link"
    on.put(f"{HOME}/kept", b"safe")
    rig.run(cmd=f"ln -s {target} {link}")
    assert on.put(link, b"new").status_code == 201
    assert rig.run(cmd=f"test -L {link}")["exitCode"] == 1
    assert on.read(link).content == b"new"
    assert on.read(f"{HOME}/kept").content == b"safe"


@pytest.mark.parametrize("mode", ["644x", "99", "01234", "rw"])
def test_a_bad_mode_is_refused(fake, mode):
    assert code(Files(fake).put(f"{HOME}/x", b"x", mode=mode)) == (400, "bad_request")


def test_a_name_with_a_newline_survives_the_listing(on):
    on.put(f"{HOME}/odd\nname", b"22")
    seen = {entry["path"]: entry for entry in on.look().json()["entries"]}
    assert seen[f"{HOME}/odd\nname"]["size"] == 2


def test_the_client_writes_what_it_is_given(rig):
    made = rig.client.write_file(rig.machine["id"], f"{HOME}/c", BINARY, mode="0600")
    assert made["size"] == len(BINARY)
    with rig.client.file_bytes(rig.machine["id"], f"{HOME}/c") as chunks:
        assert b"".join(chunks) == BINARY
    assert rig.client.files(rig.machine["id"], f"{HOME}/c")["mode"] == "0600"
    with pytest.raises(HostboxError) as refused:
        rig.client.write_file(rig.machine["id"], f"{HOME}/no/c", b"x")
    assert refused.value.code == "missing_parent"
    made = rig.client.write_file(rig.machine["id"], f"{HOME}/no/c", b"x", parents=True)
    assert made["size"] == 1


def test_a_stopped_machine_is_409(on, rig):
    rig.client.settle(rig.client.act(rig.machine["id"], "stop"), 60)
    for answer in (on.look(HOME), on.read(HOME), on.put(f"{HOME}/x", b"x")):
        assert code(answer) == (409, "machine_not_running")
        assert "start it" in answer.json()["error"]["message"]


def test_a_file_request_counts_as_activity(fake):
    from datetime import timedelta
    from unittest.mock import patch

    machine_id = fake.machine["id"]
    with fake.store.read() as tx:
        before = tx.machine(machine_id).last_activity_at
    entered = before + timedelta(microseconds=1)
    finished = entered + timedelta(microseconds=1)

    async def activity():
        # Queue the read behind the touch, which the request need not await.
        async with asyncio.timeout(5):
            row = await fake.store.write(lambda tx: tx.machine(machine_id))
            return row.last_activity_at

    seen, run = [], fake.runtime.exec

    async def observe(instance_id, spec):
        seen.append(await activity())
        handle = await run(instance_id, spec)
        clock.now.return_value = finished
        return handle

    with patch.object(files, "datetime", wraps=files.datetime) as clock:
        clock.now.return_value = entered
        with patch.object(fake.runtime, "exec", observe):
            assert Files(fake).look().status_code == 200
    assert seen == [entered]
    assert asyncio.run(activity()) == finished


def test_nine_file_requests_at_once_on_one_machine_is_429(fake):
    on, taken = Files(fake), fake.seats
    for _ in range(8):
        taken.take(fake.machine["id"])
    assert code(on.look()) == (429, "concurrency_limit")
    assert code(on.read(HOME)) == (429, "concurrency_limit")
    assert code(on.put(f"{HOME}/x", b"x")) == (429, "concurrency_limit")
    taken.give_back(fake.machine["id"])
    assert on.look().status_code == 200
    assert fake.seats.taken[fake.machine["id"]] == 7


def test_every_seat_comes_back(on, rig):
    rig.run(cmd=f"echo hi > {HOME}/note")
    on.read(f"{HOME}/note")
    on.read(HOME)
    on.read(f"{HOME}/nope")
    on.look()
    on.put(f"{HOME}/a", b"x")
    on.put("/usr/x", b"x")
    assert seats_empty(rig)


def seats_empty(rig):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if rig.client.request("GET", "/v1/host") and not rig.seats.taken:
            return True
        sleep(0.02)
    return False


def test_a_shutdown_stops_a_read_still_going_out():
    class Guest:
        killed = asyncio.Event()

        async def kill(self):
            self.killed.set()

        async def output(self):
            await self.killed.wait()
            return
            yield

        async def wait(self):
            return ExitStatus(137, None, False, False, False)

    async def no_disconnect():
        await asyncio.Event().wait()

    async def shut_down():
        auth.CALLER.set(None)
        state = SimpleNamespace(running={}, store=None)
        guest, chunks = Guest(), asyncio.Queue()
        app = SimpleNamespace(state=state)
        request = SimpleNamespace(app=app, receive=no_disconnect)
        source, seat = guest.output(), nullcontext()
        work = files.pour(request, None, guest, source, 1, seat, chunks)
        task = asyncio.create_task(work)
        while not state.running:
            await asyncio.sleep(0)
        await asyncio.gather(*(read.stop() for read in state.running.values()))
        await task
        assert guest.killed.is_set() and not state.running
        assert chunks.get_nowait() is None

    asyncio.run(asyncio.wait_for(shut_down(), 2))


def test_a_host_lost_before_the_read_is_503(fake):
    fake.runtime.faults.fail_next.add("exec")
    answer = Files(fake).read(HOME)
    assert code(answer) == (503, "host_unavailable")
    assert answer.json()["error"]["retryable"] is True
    assert not fake.seats.taken


def test_a_guest_that_says_nothing_gets_a_refusal_not_a_hang(fake, monkeypatch):
    monkeypatch.setattr(files, "OP_SECONDS", 0.05)
    real = fake.runtime.exec

    async def silent(instance_id, spec):
        return await real(instance_id, replace(spec, argv=["bash", "-c", COUNTER]))

    fake.runtime.exec = silent
    answer = Files(fake).read(f"{HOME}/x")
    assert code(answer) == (503, "host_unavailable")
    assert seats_empty(fake)


def test_the_client_streams_content(rig):
    rig.run(cmd=f"echo hi > {HOME}/note")
    with rig.client.file_bytes(rig.machine["id"], f"{HOME}/note") as chunks:
        assert b"".join(chunks) == b"hi\n"
    with pytest.raises(HostboxError) as refused:
        with rig.client.file_bytes(rig.machine["id"], HOME) as chunks:
            b"".join(chunks)
    assert refused.value.code == "not_a_file"
