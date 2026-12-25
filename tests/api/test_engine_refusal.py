import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading

import pytest

from hostbox.daemon import NOT_YET
from hostbox.host.units import REFUSED

TOO_NEW = "client version 1.44 is too new. Maximum supported API version is 1.41"
TOO_OLD = (
    "client version 1.44 is too old. Minimum supported API version is 1.45, "
    "please upgrade your client to a newer version"
)


def engine(status: int, message: str, heard: list[str]):
    """A stand-in Docker engine on a socket, answering every request alike."""
    body = json.dumps({"message": message}).encode()

    class Answer(socketserver.StreamRequestHandler):
        def handle(self):
            heard.append(self.rfile.readline().decode().strip())
            head = f"HTTP/1.1 {status} X\r\nContent-Length: {len(body)}\r\n\r\n"
            self.wfile.write(head.encode() + body)

    folder = tempfile.mkdtemp(dir="/tmp")
    server = socketserver.UnixStreamServer(f"{folder}/docker.sock", Answer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, folder


def up_against(tmp_path, status: int, message: str):
    heard: list[str] = []
    server, folder = engine(status, message, heard)
    env = {
        "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "HOSTBOX_PORT": "0",
        "DOCKER_SOCKET": f"{folder}/docker.sock",
    }  # fmt: skip
    run = [sys.executable, "-m", "hostbox", "up", "--runtime", "docker"]
    try:
        done = subprocess.run(run, capture_output=True, text=True, env=env, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
        shutil.rmtree(folder)
    assert heard == ["GET /v1.44/version HTTP/1.0"]
    return done


@pytest.mark.parametrize("words", [TOO_NEW, TOO_OLD])
def test_an_engine_that_refuses_the_api_version_is_a_refusal(tmp_path, words):
    done = up_against(tmp_path, 400, words)
    assert done.returncode == REFUSED
    line = done.stderr.strip()
    assert "\n" not in line and line.startswith("hostbox: ")
    assert words in line and "Engine API 1.44" in line and "Docker Engine 25" in line


def test_an_engine_that_is_busy_is_tried_again(tmp_path):
    done = up_against(tmp_path, 503, "the engine is starting")
    assert done.returncode == NOT_YET
    said = done.stderr.strip()
    assert said == "hostbox: cannot reach Docker: the engine is starting"


def test_a_refusal_over_two_lines_is_one_line_with_all_its_words(tmp_path):
    done = up_against(tmp_path, 400, TOO_NEW.replace(". ", ".\n"))
    line = done.stderr.strip()
    assert done.returncode == REFUSED and "\n" not in line and TOO_NEW in line
