"""Reach a remote hostboxd through an SSH tunnel."""

import json
import os
import re
import secrets
import select
import shlex
import shutil
import socket
import subprocess
import sys
import termios
from collections.abc import Callable
from getpass import getpass
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock
from time import monotonic, sleep
from typing import NamedTuple
from urllib.parse import urlsplit

from hostbox.client.client import HostboxError, HostKeyRefused, made_here

HOSTBOXD = "127.0.0.1:8817"
OPEN_SECONDS = 30
POLL_SECONDS = 0.02
OPTIONS = ("-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15")
# A ControlPath in the owner's SSH config makes even ControlMaster=no hand the work
# to a live master and exit, so none keeps it off one. ControlMaster=no keeps it
# from becoming one, whose ControlPersist would outlive our ssh and its forward.
ALONE = ("-o", "ControlMaster=no", "-o", "ControlPath=none")
PART = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")
ADDRESS = re.compile(r"[A-Za-z0-9_:][A-Za-z0-9._:-]*")
HOST_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]{68}")
KEY_FILE = "/etc/ssh/ssh_host_ed25519_key.pub"
KEY_REFUSED = "Host key verification failed"


class Ssh(NamedTuple):
    destination: str
    port: int | None = None
    # A Mac's virtual machine: Lima's config and identity, and this host key only.
    key: str = ""

    def command(self, *rest: str) -> list[str]:
        port = ["-p", str(self.port)] if self.port else []
        return ["ssh", *rest, *ALONE, *port, self.destination]


def parse_ssh(address: str) -> Ssh:
    parts = urlsplit(address)
    user, port = parts.username, parts.port
    host = parts.netloc.rpartition("@")[2].removesuffix(f":{port}").strip("[]")
    if parts.password or parts.path or parts.query or parts.fragment:
        raise ValueError("an ssh target is ssh://USER@ADDR and nothing more")
    if not ADDRESS.fullmatch(host) or not (user is None or PART.fullmatch(user)):
        raise ValueError(f"{address!r} is not a user and an address")
    return Ssh(f"{user}@{host}" if user else host, port)


def lima_ssh(address: str) -> Ssh:
    """lima://NAME#KEY: the virtual machine Lima calls NAME, proved by KEY."""
    name, _, key = address.removeprefix("lima://").partition("#")
    if not PART.fullmatch(name) or not HOST_KEY.fullmatch(key):
        raise ValueError(f"{address!r} is not a Lima virtual machine and its key")
    return Ssh(f"lima-{name}", key=key)


def tunnel_command(ssh: Ssh, path: str) -> list[str]:
    pinned = []
    if ssh.key:
        # Lima's own config trusts any key at its port, which a squatter can hold
        # while the virtual machine is down; the command line beats the file.
        lima = Path(os.environ.get("LIMA_HOME") or Path.home() / ".lima")
        config = lima / ssh.destination.removeprefix("lima-") / "ssh.config"
        known = Path(path).with_name("known_hosts")
        pinned = ["-F", str(config)] + [w for x in (
            "StrictHostKeyChecking=yes", "NoHostAuthenticationForLocalhost=no",
            f"UserKnownHostsFile={known}", "GlobalKnownHostsFile=/dev/null",
            f"HostKeyAlias={ssh.destination}", "HostKeyAlgorithms=ssh-ed25519",
            "UpdateHostKeys=no", "KnownHostsCommand=none",
        ) for w in ("-o", x)]  # fmt: skip
    return ssh.command("-N", "-L", f"{path}:{HOSTBOXD}", *OPTIONS, *pinned)


# No saved host has this name. A command sent to a host names it, so the account
# there cannot send it on to a host of its own.
HERE = "."


def on_host(
    ssh: Ssh, *words: str, given: str | None = None
) -> tuple[int | None, str, str]:
    """sshd joins the words after the destination and hands them to the
    login shell, so each word is quoted to arrive as typed. What is given
    goes on the session's stdin, never on a command line."""
    # A piped value leaves stdin no terminal, while the person still has one.
    terminal = sys.stdin.isatty() or (given is not None and has_terminal())
    options = ["-T"] + ([] if terminal else ["-o", "BatchMode=yes"])
    command = ("sudo", "-n", *words[1:])
    result = ran([*ssh.command(*options), *map(shlex.quote, command)], given)
    status, out, said = result
    # A command that answered ran: only one that said nothing may be sudo's refusal.
    asks = status == 1 and terminal and not out.strip()
    if asks and ran([*ssh.command(*options), "sudo", "-n", "true"])[0] == 1:
        try:
            if given is not None:
                return with_password(ssh, command, given)
            return with_terminal(ssh, words)
        except OSError:
            return None, "", "no terminal available for sudo"
    if status and "command not found" in said:
        return status, out, "hostbox is not installed or not on sudo's PATH"
    return status, out, " ".join(said.splitlines())


def has_terminal() -> bool:
    try:
        os.close(os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY))
    except OSError:
        return False
    return True


def with_password(ssh: Ssh, command, given: str) -> tuple[int | None, str, str]:
    """sudo -S takes the first line of stdin as the password, and the command
    the rest. Both sudo runs share a parent, so the second uses the first's
    timestamp, and a wrong password ends the session before the rest is read.
    The exit keeps the shell from exec'ing the second in its parent's place."""
    password = getpass("sudo password on host: ")
    script = (
        'exec 3<&0; IFS= read -r p; printf "%s\\n" "$p" | '
        f'{{ sudo -S -p "" -v && {shlex.join(command)} <&3; exit $?; }}'
    )
    sent = [*ssh.command("-T"), "sh", "-c", shlex.quote(script)]
    status, out, said = ran(sent, f"{password}\n{given}")
    if status and not out.strip():
        said = "sudo authentication failed, or the command failed"
    return status, out, said


def pty_result(wire: str, marker: str) -> tuple[int | None, str, str]:
    wire = wire.replace("\r\n", "\n")
    # The last frame: the shell writes its own last, after anything a user of
    # the host put on the terminal while the owner typed.
    end = wire.rfind(f"\n{marker}-end\n")
    found = re.finditer(r"\n" + re.escape(marker) + r":(\d+)\n", wire[: max(end, 0)])
    frame = next(iter(reversed(list(found))), None)
    end = end if frame else -1
    status, out = (None, "")
    if end >= 0:
        status, out = int(frame[1]), wire[frame.end() : end] + "\n"
    if status == 0:
        return status, out, ""
    if status == 127 or (status and "command not found" in wire):
        said = "hostbox is not installed or not on sudo's PATH"
    elif status == 1 and not out.strip():
        said = "sudo authentication failed or cancelled, or command failed (exit 1)"
    elif status is not None:
        said = f"the command failed on the host (exit {status})"
    else:
        said = "sudo authentication failed or cancelled, or SSH command failed"
    return status, out, said


def with_terminal(ssh: Ssh, words: tuple[str, ...]) -> tuple[int | None, str, str]:
    marker = "hostbox-" + secrets.token_hex(16)
    prompt = marker + "-password:"
    command = shlex.join(("sudo", "-p", prompt, *words[1:]))
    # The shell holds stdout in memory, separate from sudo's terminal prompt.
    # Its builtin printf sends the result to our pipe, never an exec argv or file.
    script = (
        f"out=$({command}); status=$?; "
        f'printf \'\\n{marker}:%s\\n%s\\n{marker}-end\\n\' "$status" "$out"'
    )
    wire, prompts, warned = b"", 0, False
    hint = "; pass its code with --pair" if words[2] == "pair" else ""
    fallback = (
        "\nsudo on host is waiting for input the client cannot show; "
        f"run {shlex.join(words)} on host{hint}\n"
    ).encode()
    with open("/dev/tty", "r+b", buffering=0) as tty:
        attrs = termios.tcgetattr(tty)
        try:
            with subprocess.Popen(
                [*ssh.command("-tt"), "sh", "-c", shlex.quote(script)],
                stdin=tty,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            ) as process:
                try:
                    deadline = monotonic() + 120
                    while True:
                        if monotonic() >= deadline:
                            return None, "", "sudo timed out; try again"
                        if not select.select(
                            [process.stdout],
                            [],
                            [],
                            max(0, min(5, deadline - monotonic())),
                        )[0]:
                            if not warned and not prompts:
                                tty.write(fallback)
                                warned = True
                            continue
                        chunk = os.read(process.stdout.fileno(), 4096)
                        if not chunk:
                            break
                        wire += chunk
                        count = wire.count(prompt.encode())
                        if count > prompts:
                            text = (
                                b"sudo password on host: "
                                if not prompts
                                else b"\nsudo password incorrect; try again: "
                            )
                            tty.write(text)
                            prompts = count
                finally:
                    if process.poll() is None:
                        process.terminate()
                    process.wait()
        except (OSError, KeyboardInterrupt):
            return None, "", "sudo cancelled or SSH command failed"
        finally:
            termios.tcsetattr(tty, termios.TCSADRAIN, attrs)
            if prompts:
                tty.write(b"\n")
    return pty_result(wire.decode(errors="replace"), marker)


def in_lima(
    name: str, *words: str, given: str | None = None
) -> tuple[int | None, str, str]:
    """limactl shell quotes each word for the guest's shell itself."""
    if not PART.fullmatch(name):
        return None, "", f"{name!r} is not a Lima virtual machine's name"
    return ran(["limactl", "shell", "--workdir", "/", name, *words], given)


def lima_key(name: str) -> tuple[str, str]:
    """The virtual machine's host key, read as root through Lima's shell, or why not."""
    status, out, said = in_lima(name, "cat", KEY_FILE)
    key = " ".join(out.split()[:2])
    if status == 0 and HOST_KEY.fullmatch(key):
        return key, ""
    return "", said or out.strip() or f"it exited {status}"


def lima_status(name: str) -> str:
    for line in ran(["limactl", "list", "--format", "json"])[1].splitlines():
        try:
            vm = json.loads(line)
        except ValueError:
            continue
        if isinstance(vm, dict) and vm.get("name") == name:
            return str(vm.get("status"))
    return "not listed by limactl"


def ran(command: list[str], given: str | None = None) -> tuple[int | None, str, str]:
    stdin = {"stdin": subprocess.DEVNULL} if given is None else {"input": given}
    try:
        done = subprocess.run(
            command, capture_output=True, text=True, timeout=OPEN_SECONDS, **stdin
        )
    except (OSError, subprocess.TimeoutExpired) as cause:
        return None, "", str(cause)
    return done.returncode, done.stdout, done.stderr.strip()


def fetch_code(ssh: Ssh) -> str:
    status, out, said = on_host(ssh, "sudo", "hostbox", "pair", f"--host={HERE}")
    if (
        status == 0
        and (lines := out.split())
        and re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}-?[0-9A-HJKMNP-TV-Z]{4}", lines[-1])
    ):
        return lines[-1]
    message = f"{said}; run sudo hostbox pair on the host and pass the code with --pair"
    raise HostboxError(made_here("host_unavailable", message, False))


class Tunnel:
    """An httpx transport by handle_request and close, so httpx loads only here."""

    def __init__(self, ssh: Ssh, repin: Callable[[str], str] | None = None) -> None:
        self.ssh, self.folder = ssh, Path(mkdtemp(prefix="hostbox-"))
        # Given the refusal, a new host key for a Mac's virtual machine, once.
        self.repin = repin
        self.path, self.said = self.folder / "tunnel", self.folder / "ssh.log"
        self.process: subprocess.Popen | None = None
        self.viewport = None
        self.turn = Lock()
        from httpx import HTTPTransport

        self.http = HTTPTransport(uds=str(self.path))
        self.pin()

    def pin(self) -> None:
        if key := self.ssh.key:
            (self.folder / "known_hosts").write_text(f"{self.ssh.destination} {key}\n")

    def handle_request(self, request):
        self.ensure()
        return self.http.handle_request(request)

    def ensure(self) -> None:
        with self.turn:
            if self.process is None or self.process.poll() is not None:
                self.open()

    def dial(self) -> socket.socket:
        self.ensure()
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.connect(str(self.path))
        except OSError:
            sock.close()
            raise
        return sock

    def for_a_browser(self, url: str) -> str:
        """Lima forwards hostboxd's port to the Mac's own loopback. An ssh:// host's
        link moves to a loopback port this process serves until it closes."""
        if self.ssh.key:
            return url
        with self.turn:
            if self.viewport is None:
                from hostbox.client.viewport import Viewport

                self.viewport = Viewport(self.dial, HOSTBOXD)
        moved = urlsplit(url)._replace(scheme="http", netloc=self.viewport.address)
        return moved.geturl()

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
            raise ConnectionError(f"cannot run ssh: {cause}") from cause
        deadline = monotonic() + OPEN_SECONDS
        while monotonic() < deadline:
            if self.process.poll() is not None:
                said = self.said.read_text().strip() or (
                    f"ssh exited at once with status {self.process.returncode}"
                    " and wrote nothing"
                )
                said = f"ssh to {self.ssh.destination}: {said}"
                if self.ssh.key and KEY_REFUSED in said:
                    if not (repin := self.repin):
                        again = "hostbox connect local pairs this computer again"
                        raise HostKeyRefused(f"{said}; {again}")
                    self.repin = None
                    self.ssh = self.ssh._replace(key=repin(said))
                    self.pin()
                    return self.open()
                said += "; hostbox up starts the virtual machine" * bool(self.ssh.key)
                raise ConnectionError(said)
            if self.listening():
                return
            sleep(POLL_SECONDS)
        self.stop()
        said = f"ssh to {self.ssh.destination} did not open in {OPEN_SECONDS} seconds"
        raise ConnectionError(said)

    def stop(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            self.process.wait()

    def close(self) -> None:
        if self.viewport is not None:
            self.viewport.close()
        self.stop()
        self.http.close()
        shutil.rmtree(self.folder, ignore_errors=True)
