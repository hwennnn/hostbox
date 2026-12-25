import json
import socketserver
import subprocess
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from install_fakes import FACTS

from hostbox.host import install as host
from hostbox.host import volumes
from hostbox.host.box import Box, Failed

DOWN = 'VolumeDriver.List: plugin "nfs-store" not found'


@pytest.fixture
def tmp_path():
    """A socket's path must fit in about 100 bytes."""
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        yield Path(short)


@contextmanager
def engine_at(path: Path, volumes: list[str], warnings: list[str] | None):
    """The Engine API's `GET /volumes`: what the drivers that answered listed, and
    the warning of each that could not; and `DELETE /volumes/<name>`."""
    asked, removed = [], []

    class Answer(socketserver.StreamRequestHandler):
        def handle(self):
            line = self.rfile.readline().decode()
            while self.rfile.readline() not in (b"\r\n", b""):
                pass
            target = urlsplit(line.split()[1])
            if line.startswith("DELETE "):
                removed.append(unquote(target.path))
                self.wfile.write(b"HTTP/1.0 204 No Content\r\n\r\n")
                return
            filters = parse_qs(target.query).get("filters", ["{}"])[0]
            asked.append((target.path, json.loads(unquote(filters))))
            listing = [{"Name": n, "Driver": "local"} for n in volumes]
            body = json.dumps({"Volumes": listing, "Warnings": warnings}).encode()
            head = f"HTTP/1.0 200 OK\r\nContent-Length: {len(body)}\r\n\r\n"
            self.wfile.write(head.encode() + body)

    path.parent.mkdir(parents=True, exist_ok=True)
    server = socketserver.ThreadingUnixStreamServer(str(path), Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield asked, removed
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("warnings", [[DOWN], None])
def test_purge_removes_on_the_engine_it_listed_and_says_when_in_part(
    box, machine, release, capsys, warnings
):
    """`DOCKER_HOST` or a context may point the CLI at another engine, where a
    volume of the same name is another's."""
    done = host.install(box, release, FACTS)
    ours = [f"hostbox-disk-{done.install_id}-m1", "shared-name"]
    elsewhere = {"shared-name": "someone-else"}

    def cli(argv):
        if tuple(argv[:3]) == ("docker", "volume", "rm"):
            [elsewhere.pop(name, None) for name in argv[3:]]
        return machine(argv)

    capsys.readouterr()
    with engine_at(machine.root / volumes.SOCKET[1:], ours, warnings) as (asked, gone):
        host.uninstall(replace(box, run=cli), lambda: None, "host-1", True, "host-1")
    label = f"hostbox.install={done.install_id}"
    assert asked == [("/v1.44/volumes", {"label": [label]})]
    assert gone == [f"/v1.44/volumes/{name}" for name in ours]
    assert elsewhere == {"shared-name": "someone-else"}
    assert not [c for c in machine.calls if "volume" in c[:4]]
    said = capsys.readouterr().out
    if warnings:
        last = said.strip().splitlines()[-2:]
        assert "listed volumes in part" in last[0] and DOWN in last[0]
        assert last[1].endswith(f"docker volume ls --filter label={label}")
    else:
        assert "in part" not in said and "docker volume ls" not in said


def test_purge_with_no_answer_from_the_engine_api_says_what_it_cannot_know(
    box, machine, release, capsys
):
    done = host.install(box, release, FACTS)
    label = f"label=hostbox.install={done.install_id}"
    pinned = ("docker", "volume")

    def cli(argv):
        if tuple(argv) == (*pinned, "ls", "-q", "--filter", label):
            return machine.calls.append(tuple(argv)) or "v1\nv2\n"
        return machine(argv)

    capsys.readouterr()
    host.uninstall(replace(box, run=cli), lambda: None, "host-1", True, "host-1")
    assert (*pinned, "rm", "v1", "v2") in machine.calls
    last = capsys.readouterr().out.strip().splitlines()[-1]
    assert "may have left out" in last
    assert last.endswith(f"docker volume ls --filter {label}")


@pytest.mark.docker
def test_the_engine_lists_and_removes_this_install_volumes():
    root = Path("/")
    if not (root / volumes.SOCKET.lstrip("/")).exists():
        pytest.skip(f"no engine at {volumes.SOCKET}")
    label = f"hostbox.install=purge-listing-{uuid.uuid4()}"
    name = subprocess.run(
        ("docker", "volume", "create", "--label", label),
        check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    box = Box(ready=lambda: None, root=root)
    try:
        found = volumes.listed(box, label)
        volumes.purge(box, f"label={label}")
    finally:
        subprocess.run(("docker", "volume", "rm", "-f", name), check=True)
    assert found == ([name], [])
    assert volumes.listed(box, label) == ([], [])


def test_purge_with_no_engine_at_hostboxds_socket_goes_on_and_says_so(
    box, machine, release, capsys
):
    done = host.install(box, release, FACTS)
    label = f"label=hostbox.install={done.install_id}"

    def cli(argv):
        if tuple(argv[:2]) == ("docker", "volume"):
            raise Failed("Cannot connect to the Docker daemon")
        return machine(argv)

    capsys.readouterr()
    host.uninstall(replace(box, run=cli), lambda: None, "host-1", True, "host-1")
    said = capsys.readouterr().out.strip().splitlines()
    assert [line for line in said if "no engine answers" in line.lower()
            and line.endswith(f"docker volume ls --filter {label}")]  # fmt: skip
