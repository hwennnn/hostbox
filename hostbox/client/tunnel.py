import re
import shlex
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock
from time import monotonic, sleep
from urllib.parse import urlsplit

import httpx

from hostbox.client.client import HostboxError, made_here

HOSTBOXD = "127.0.0.1:8817"
OPEN_SECONDS = 30
POLL_SECONDS = 0.02
OPTIONS = ("-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15")
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
ADDRESS = re.compile(r"[A-Za-z0-9_:][A-Za-z0-9._:-]*")


@dataclass(frozen=True)
class Ssh:
    destination: str
    port: int | None = None

    def command(self, *rest: str) -> list[str]:
        port = ["-p", str(self.port)] if self.port else []
        return ["ssh", *rest, *port, self.destination]


def parse_ssh(address: str) -> Ssh:
    parts = urlsplit(address)
    user, port = parts.username, parts.port
    host = parts.netloc.rpartition("@")[2].removesuffix(f":{port}").strip("[]")
    if parts.password or parts.path or parts.query or parts.fragment:
        raise ValueError("an ssh target is ssh://USER@ADDR and nothing more")
    if not ADDRESS.fullmatch(host) or not (user is None or PART.fullmatch(user)):
        raise ValueError(f"{address!r} is not a user and an address")
    return Ssh(f"{user}@{host}" if user else host, port)


def tunnel_command(ssh: Ssh, path: str) -> list[str]:
    return ssh.command("-N", "-L", f"{path}:{HOSTBOXD}", *OPTIONS)


# No saved host has this name. A command sent to a host names it, so the account
# there cannot send it on to a host of its own.
HERE = "."


def on_host(ssh: Ssh, *words: str) -> tuple[int | None, str, str]:
    """sshd joins the words after the destination and hands them to the
    login shell, so each word is quoted to arrive as typed."""
    return ran([*ssh.command(), *map(shlex.quote, words)])


def in_lima(name: str, *words: str) -> tuple[int | None, str, str]:
    """limactl shell quotes each word for the guest's shell itself."""
    if not PART.fullmatch(name):
        return None, "", f"{name!r} is not a Lima virtual machine's name"
    return ran(["limactl", "shell", "--workdir", "/", name, *words])


def ran(command: list[str]) -> tuple[int | None, str, str]:
    try:
        done = subprocess.run(
            command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=OPEN_SECONDS,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as cause:
        return None, "", str(cause)
    return done.returncode, done.stdout, done.stderr.strip()


def fetch_code(ssh: Ssh) -> str:
    status, out, said = on_host(ssh, "sudo", "hostbox", "pair", f"--host={HERE}")
    if status == 0 and (lines := out.split()):
        return lines[-1]
    message = f"{said}; run sudo hostbox pair on the host and pass the code with --pair"
    raise HostboxError(made_here("host_unavailable", message, False))


class Tunnel(httpx.BaseTransport):
    def __init__(self, ssh: Ssh) -> None:
        self.ssh, self.folder = ssh, Path(mkdtemp(prefix="hostbox-"))
        self.path, self.said = self.folder / "tunnel", self.folder / "ssh.log"
        self.process: subprocess.Popen | None = None
        self.turn = Lock()
        self.http = httpx.HTTPTransport(uds=str(self.path))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        with self.turn:
            if self.process is None or self.process.poll() is not None:
                self.open()
        return self.http.handle_request(request)

    def listening(self) -> bool:
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(self.path))
            except OSError:
                return False
        return True

    def open(self) -> None:
        self.path.unlink(missing_ok=True)
        command = tunnel_command(self.ssh, str(self.path))
        try:
            with self.said.open("w") as log:
                self.process = subprocess.Popen(
                    command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=log,
                )  # fmt: skip
        except OSError as cause:
            raise httpx.ConnectError(f"cannot run ssh: {cause}") from cause
        deadline = monotonic() + OPEN_SECONDS
        while monotonic() < deadline:
            if self.process.poll() is not None:
                said = self.said.read_text().strip()
                raise httpx.ConnectError(f"ssh to {self.ssh.destination}: {said}")
            if self.listening():
                return
            sleep(POLL_SECONDS)
        self.stop()
        said = f"ssh to {self.ssh.destination} did not open in {OPEN_SECONDS} seconds"
        raise httpx.ConnectError(said)

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait()

    def close(self) -> None:
        self.stop()
        self.http.close()
        shutil.rmtree(self.folder, ignore_errors=True)
