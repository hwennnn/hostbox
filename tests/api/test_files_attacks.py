import hashlib
import resource
import sys
from contextlib import closing
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
from test_files_contract import HOME, Files, code, opened, seats_empty

from hostbox.api import files

pytestmark = pytest.mark.docker
PEAK_UNIT = 1 if sys.platform == "darwin" else 1024
SWAPPING = f"""cd {HOME}; mkfifo fifo; mkdir d; echo good > good; ln -s /dev/zero zero
while :; do
    for name in good fifo zero d; do ln -sfT "$name" next; mv -T next swap; done
done"""


def peak():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * PEAK_UNIT


@pytest.fixture
def on(docker):
    return Files(docker)


def test_a_symlink_out_of_data_stays_in_the_guest(on, docker):
    docker.run(cmd=f"ln -s /etc/hostname {HOME}/out")
    guest = docker.run(cmd="cat /etc/hostname")["stdout"].encode()
    assert on.read(f"{HOME}/out").content == guest
    assert guest != open("/etc/hosts", "rb").read()


def test_a_path_with_dots_reaches_only_what_exec_reaches(on, docker):
    answer = on.read(f"{HOME}/../../etc/passwd")
    assert b"\nagent:x:" in answer.content
    assert answer.content.decode() == docker.run(cmd="cat /etc/passwd")["stdout"]
    assert code(on.read("/etc/shadow")) == (404, "not_found")
    assert code(on.read(f"{HOME}/../../etc/shadow")) == (404, "not_found")


def test_a_symlink_to_a_device_is_not_a_file(on, docker):
    docker.run(cmd=f"ln -s /dev/zero {HOME}/zero")
    assert code(on.read(f"{HOME}/zero")) == (409, "not_a_file")
    assert code(on.look(f"{HOME}/zero")) == (409, "not_a_file")


def test_a_fifo_is_refused_at_once(on, docker):
    docker.run(cmd=f"mkfifo {HOME}/pipe")
    began = monotonic()
    assert code(on.read(f"{HOME}/pipe")) == (409, "not_a_file")
    assert code(on.look(f"{HOME}/pipe")) == (409, "not_a_file")
    assert monotonic() - began < 5


def test_a_dangling_link_is_not_found(on, docker):
    docker.run(cmd=f"ln -s /nowhere {HOME}/gone")
    assert code(on.read(f"{HOME}/gone")) == (404, "not_found")


def test_a_listing_shows_a_link_as_a_link_and_does_not_follow_it(on, docker):
    docker.run(cmd=f"ln -s /etc {HOME}/etc; printf x > {HOME}/'odd\nname'")
    seen = {entry["path"]: entry for entry in on.look().json()["entries"]}
    assert seen[f"{HOME}/etc"]["type"] == "other"
    assert seen[f"{HOME}/odd\nname"]["size"] == 1


def test_a_listing_stops_at_5000_entries(on, docker):
    made = f"cd {HOME} && mkdir many && cd many && seq 5100 | xargs touch"
    assert docker.run(cmd=made)["exitCode"] == 0
    assert len(on.names(f"{HOME}/many")) == files.ENTRY_CAP


def test_a_mod_time_past_the_calendar_is_no_crash(on, docker):
    docker.run(cmd="touch -d @99999999999 /tmp/late")
    assert on.look("/tmp/late").json()["modTime"].startswith("5138-")
    assert on.look("/tmp").status_code == 200


def test_a_path_swapped_under_the_read_never_yields_what_was_refused(
    on, docker, monkeypatch
):
    monkeypatch.setattr(files, "OP_SECONDS", 2)
    sent = {"cmd": SWAPPING, "timeoutSeconds": 15, "timeout": 40}
    swapping = Thread(target=docker.post, kwargs=sent, daemon=True)
    swapping.start()
    sleep(0.5)
    outcomes = set()
    deadline = monotonic() + 13
    while monotonic() < deadline:
        answer = on.read(f"{HOME}/swap")
        outcomes.add(answer.status_code)
        if answer.status_code == 200:
            assert answer.content == b"good\n"
        outcomes.add(on.look(f"{HOME}/swap").status_code)
    swapping.join(30)
    assert 200 in outcomes
    assert outcomes <= {200, 404, 409, 503}
    assert seats_empty(docker)


def test_a_file_that_grows_under_the_read_stops_at_its_size(on, docker):
    docker.run(cmd=f"head -c 1000000 /dev/zero > {HOME}/grow")
    growing = "while :; do head -c 65536 /dev/zero; done"
    feed = f"({growing}) >> {HOME}/grow"
    Thread(
        target=docker.post, kwargs={"cmd": feed, "timeoutSeconds": 5, "timeout": 20},
        daemon=True,
    ).start()  # fmt: skip
    sleep(0.5)
    answer = on.read(f"{HOME}/grow")
    assert len(answer.content) == int(answer.headers["content-length"])


def test_a_file_that_shrinks_under_the_read_is_a_broken_response(on, docker):
    docker.run(cmd=f"truncate -s 300M {HOME}/shrink")
    address = f"{on.base}/content"
    with pytest.raises(httpx.RemoteProtocolError):
        with docker.http.stream(
            "GET", address, params={"path": f"{HOME}/shrink"}
        ) as response:
            chunks = response.iter_bytes()
            next(chunks)
            docker.run(cmd=f": > {HOME}/shrink")
            for _ in chunks:
                pass
    assert seats_empty(docker)


def test_a_huge_file_passes_through_in_bounded_memory(on, docker):
    docker.run(cmd=f"truncate -s 1G {HOME}/huge")
    before = peak()
    seen = 0
    params = {"path": f"{HOME}/huge"}
    with docker.http.stream("GET", f"{on.base}/content", params=params) as response:
        assert response.headers["content-length"] == str(2**30)
        for chunk in response.iter_bytes():
            seen += len(chunk)
    assert seen == 2**30
    grown = peak() - before
    assert grown < 200 * 2**20, f"the process grew {grown} bytes"
    assert seats_empty(docker)


@pytest.mark.parametrize("attempt", range(3))
def test_a_reader_that_leaves_ends_the_guest_process_and_the_seat(on, docker, attempt):
    docker.run(cmd=f"truncate -s 1G {HOME}/huge")
    params = {"path": f"{HOME}/huge"}
    with docker.http.stream("GET", f"{on.base}/content", params=params) as response:
        chunks = response.iter_bytes()
        next(chunks)
        sleep(0.05 * attempt)
        assert docker.seats.taken
        del chunks
    assert seats_empty(docker)
    assert docker.run(cmd="grep -lsx head /proc/[0-9]*/comm")["stdout"] == ""


def test_a_write_is_owned_by_agent_and_takes_its_mode(on, docker):
    on.put(f"{HOME}/mine", b"x", mode="0751")
    said = docker.run(cmd=f"stat -c '%U %a' {HOME}/mine")["stdout"]
    assert said == "agent 751\n"


def test_a_write_replaces_a_symlink_and_leaves_its_target(on, docker):
    docker.run(cmd=f"echo safe > {HOME}/victim; ln -s {HOME}/victim {HOME}/link")
    assert on.put(f"{HOME}/link", b"new").status_code == 201
    assert on.read(f"{HOME}/victim").content == b"safe\n"
    assert docker.run(cmd=f"test -L {HOME}/link")["exitCode"] == 1
    assert on.read(f"{HOME}/link").content == b"new"


def test_a_write_through_a_symlinked_folder_meets_the_read_only_root(on, docker):
    docker.run(cmd=f"ln -s /usr {HOME}/out")
    assert code(on.put(f"{HOME}/out/x", b"x")) == (400, "bad_request")
    assert code(on.put("/etc/passwd", b"x")) == (400, "bad_request")
    assert b"root:" in on.read("/etc/passwd").content


def test_a_link_that_cannot_be_replaced_is_no_folder(on, docker):
    folder = f"{HOME}/shut"
    path = f"{folder}/link"
    on.put(f"{folder}/x", b"", parents="true")
    with closing(opened(on, path, 2 * files.CHUNK)) as sent:
        sent.sendall(b"n" * files.CHUNK)
        while len(on.names(folder)) < 2:
            sleep(0.02)
        docker.run(cmd=f"ln -s {HOME} {path}; chmod a-w {folder}")
        sent.sendall(b"n" * files.CHUNK)
        assert b" 400 " in sent.recv(4096).split(b"\r\n")[0]
    assert docker.run(cmd=f"test -L {path}")["exitCode"] == 0


def test_a_folder_swapped_in_under_the_write_is_not_a_file(on, docker):
    path = f"{HOME}/target"
    with closing(opened(on, path, 2 * files.CHUNK)) as sent:
        sent.sendall(b"n" * files.CHUNK)
        while len(on.names()) < 1:
            sleep(0.02)
        docker.run(cmd=f"mkdir {path}")
        sent.sendall(b"n" * files.CHUNK)
        assert b" 409 " in sent.recv(4096).split(b"\r\n")[0]
    assert on.names() == [path]
    assert docker.run(cmd=f"test -d {path}")["exitCode"] == 0


def test_a_full_place_is_no_space_and_leaves_nothing(on, docker):
    body = (b"x" * files.CHUNK for _ in range(80))
    assert code(on.put("/tmp/big", body)) == (507, "no_space")
    assert on.names("/tmp") == []
    assert seats_empty(docker)


def test_a_half_gib_goes_in_whole_in_bounded_memory(on, docker):
    made = hashlib.sha256()
    before = peak()

    def body():
        for index in range(512):
            block = bytes([index % 256]) * 2**20
            made.update(block)
            yield block

    answer = on.http.put(
        on.base, params={"path": f"{HOME}/half"}, content=body(), timeout=300
    )
    assert answer.status_code == 201, answer.text
    assert answer.json()["size"] == 2**29
    said = docker.run(cmd=f"sha256sum {HOME}/half", timeoutSeconds=120, timeout=150)
    assert said["stdout"].split()[0] == made.hexdigest()
    grown = peak() - before
    assert grown < 200 * 2**20, f"the process grew {grown} bytes"


def test_a_reader_never_sees_half_a_write(on, docker):
    path, size = f"{HOME}/flip", files.CHUNK + 2**20
    wanted = {bytes([letter]) * size for letter in b"ab"}
    on.put(path, b"a" * size)
    writing = True

    def writer():
        while writing:
            for letter in b"ab":
                assert on.put(path, bytes([letter]) * size).status_code == 201

    worker = Thread(target=writer, daemon=True)
    worker.start()
    deadline = monotonic() + 6
    seen = set()
    while monotonic() < deadline:
        answer = on.read(path)
        assert answer.content in wanted
        seen.add(answer.content[:1])
    writing = False
    worker.join(30)
    assert seen == {b"a", b"b"}
