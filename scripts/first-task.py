#!/usr/bin/env python3
"""usage: scripts/first-task.py [--ssh-config F] [--runtime R] [--out F] TARGET TARBALL

Times each stage docs/perf/first-task/README.md names, with hostbox on PATH, ssh to
TARGET, whose sudo asks no password, and TARBALL there beside install.sh. One JSON line
to stdout and F; exits 1 on a failed stage, whose details go to stderr alone."""

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

NAME = "first-task"
STAGES = ("install", "connect", "mcp", "task", "desktopBuild", "desktop")
TOKENS = "sudo hostbox token ls --json"


class Failed(Exception):
    """A reason the record may hold, then what a refusal said, if any."""


def run(argv: list[str], env: dict) -> str:
    done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=3600)
    if done.returncode:
        print(done.stderr[-2000:] or done.stdout[-2000:], file=sys.stderr)
        what = " ".join(argv[:2] if argv[0] == "hostbox" else argv[:1])
        raise Failed(f"{what} exited {done.returncode}")
    return done.stdout


class Mcp:
    """hostbox mcp over stdio, one JSON-RPC message a line."""

    def __init__(self, env: dict):
        argv, pipe = ["hostbox", "mcp", "--host", NAME], subprocess.PIPE
        self.process = subprocess.Popen(argv, env=env, text=1, stdin=pipe, stdout=pipe)
        self.last, hello = 0, {"protocolVersion": "2025-06-18", "capabilities": {}}
        self.ask("initialize", hello | {"clientInfo": {"name": NAME, "version": "1"}})
        self.send({"method": "notifications/initialized"})

    def send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0"} | message) + "\n")
        self.process.stdin.flush()

    def ask(self, method: str, params: dict) -> dict:
        self.last += 1
        self.send({"id": self.last, "method": method, "params": params})
        for line in self.process.stdout:
            answer = json.loads(line)
            if answer.get("id") == self.last and "error" in answer:
                raise Failed(f"{method}: error {answer['error'].get('code')}")
            if answer.get("id") == self.last:
                return answer["result"]
        raise Failed(f"hostbox mcp ended before it answered {method}")

    def tool(self, tool: str, /, **arguments) -> dict:
        result = self.ask("tools/call", {"name": tool, "arguments": arguments})
        said = result["content"][0]
        answer = said if said["type"] == "image" else json.loads(said["text"])
        if result.get("isError"):
            print(f"{tool}: {said.get('text', '')[:400]}", file=sys.stderr)
            raise Failed(f"{tool}: {answer.get('code', 'refused')}", answer)
        return answer

    def close(self) -> None:
        with suppress(Exception):
            self.process.stdin.close()
            self.process.wait(30)
        self.process.kill()


class Run:
    def __init__(self, args: argparse.Namespace, home: Path):
        self.args, self.made, self.rpc, self.before, self.token = args, [], *[None] * 3
        self.nonce = f"{NAME}-{os.urandom(4).hex()}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
        (home / "bin").mkdir()
        self.home = home
        path, state = f"{home / 'bin'}:{env.get('PATH', '')}", home / ".local/state"
        self.env = env | {"HOME": str(home), "XDG_STATE_HOME": str(state), "PATH": path}

    def on_host(self, command: str) -> str:
        return run(["ssh", self.args.target, command], self.env)

    def install(self, line: dict) -> None:
        if self.args.ssh_config:
            # A saved ssh:// host opens its own tunnel: no shared ControlMaster.
            flags = f"-F {shlex.quote(self.args.ssh_config)} -o ControlMaster=no"
            ssh = shutil.which("ssh")
            if not ssh:
                raise Failed("ssh is required with --ssh-config")
            wrapper = f'exec {shlex.quote(ssh)} {flags} -o ControlPath=none "$@"'
            (self.home / "bin/ssh").write_text(f"#!/bin/sh\n{wrapper}\n")
            (self.home / "bin/ssh").chmod(0o755)
        tarball, runtime = self.args.tarball, self.args.runtime
        command = ["sudo", "sh", f"{os.path.dirname(tarball)}/install.sh"]
        command += ["--from", tarball, "--yes"] + ["--runtime", runtime] * bool(runtime)
        self.on_host(shlex.join(command))

    def connect(self, line: dict) -> None:
        self.before = {x["name"] for x in json.loads(self.on_host(TOKENS))["tokens"]}
        line["began"] = monotonic()
        address = f"ssh://{self.args.target}"
        run(["hostbox", "connect", address, "--name", NAME], self.env)
        said = run(["hostbox", "token", "create", self.nonce, "--json"], self.env)
        self.token = json.loads(said)["token"]

    def mcp(self, line: dict | None = None) -> None:
        self.rpc = Mcp(self.env | {"HOSTBOX_TOKEN": self.token, "HOSTBOX_HOST": NAME})

    def create(self, **arguments) -> str:
        arguments |= {"persistentDiskGiB": 1, "failFast": True}
        try:
            made = self.rpc.tool("create_machine", **arguments)
        except Failed as why:
            # start_failed and disk_failed name the operation of a machine they made.
            said = (why.args[1:] or [{}])[0]
            if op := isinstance(said, dict) and said.get("operationId"):
                try:
                    found = self.rpc.tool("get_operation", operation=op)
                    self.made.append(found["machineId"])
                except Exception:  # its machine may be there still: say so
                    self.made.append(f"of operation {op}")
            raise
        self.made.append(machine := made.get("machineId", made["id"]))
        if made.get("state") != "running":
            raise Failed(f"create_machine left the machine {made.get('state')}")
        return machine

    def task(self, line: dict, name: str = "ft", **more) -> str:
        machine = self.create(name=f"{name}-{self.nonce[-8:]}", **more)
        path, want = f"/data/home/{NAME}", f"{self.nonce}\n"
        cmd = f"echo {self.nonce} > {path} && cat {path}"
        said = self.rpc.tool("exec", machine=machine, cmd=cmd)["guestOutput"]
        if said["stdout"] != want:
            raise Failed("exec answered other output than the command wrote")
        back = self.rpc.tool("read_file", machine=machine, path=path)["guestOutput"]
        if back["content"] != want:
            raise Failed("read_file read other content than exec wrote")
        return machine

    def desktop_build(self, line: dict) -> None:
        self.on_host("sudo hostbox template build desktop")

    def desktop(self, line: dict) -> None:
        machine = self.task(line, "ft-desk", templateId="desktop")
        self.rpc.tool("desktop_start", machine=machine)
        shot = self.rpc.tool("desktop_screenshot", machine=machine)
        if not base64.b64decode(shot.get("data", "")).startswith(b"\x89PNG"):
            raise Failed("desktop_screenshot answered no PNG")

    def delete(self, machine: str) -> bool:
        """Through the hostbox mcp running, and then through a new one."""
        for again in (False, True):
            with suppress(Exception):
                if again:
                    self.rpc and self.rpc.close()
                    self.mcp()
                self.rpc.tool("delete_machine", machine=machine, confirm=machine)
                return True
        return False

    def revoke(self) -> list[str]:
        """The token it made, and the paired- one that hostbox connect made."""
        if self.before is None:
            return []
        try:
            listed = [x["name"] for x in json.loads(self.on_host(TOKENS))["tokens"]]
        except Exception:
            return [f"token {self.nonce} and a paired- token, unlisted"]
        left = []
        for name in listed:
            if name == self.nonce or name[:7] == "paired-" and name not in self.before:
                try:
                    self.on_host(f"sudo hostbox token revoke {shlex.quote(name)}")
                except Exception:
                    left.append(f"token {name}")
        return left

    def clean_up(self) -> list[str]:
        left = [f"machine {x}" for x in self.made
                if x.startswith("of ") or not self.delete(x)]  # fmt: skip
        with suppress(Exception):
            self.rpc and self.rpc.close()
        return left + self.revoke()


def main() -> int:
    parser = argparse.ArgumentParser(usage=__doc__.split("\n")[0][7:])
    for flag in "--ssh-config", "--runtime", "--out", "target", "tarball":
        parser.add_argument(flag)
    args, stage = parser.parse_args(), None
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    line = {"at": datetime.now(UTC).isoformat(timespec="seconds")}
    with tempfile.TemporaryDirectory(prefix=f"{NAME}.") as home:
        trip = Run(args, Path(home))
        try:
            for stage in STAGES:
                line["began"] = monotonic()
                getattr(trip, re.sub("B", "_b", stage))(line)
                line[stage] = round(monotonic() - line.pop("began"), 2)
        except (Exception, KeyboardInterrupt) as why:  # SIGTERM too, below
            print(f"{stage}: {why!r}", file=sys.stderr)
            reason = why.args[0] if isinstance(why, Failed) else type(why).__name__
            line |= {"failed": stage, "error": reason[:200]}
        finally:
            line.pop("began", None)
            if left := trip.clean_up():
                line["left"] = left
    sums = {"total": STAGES[:4], "desktopTotal": STAGES[:3] + STAGES[4:]}
    for total, stages in sums.items():  # a failed desktop leaves the first task done
        if all(s in line for s in stages):
            line[total] = round(sum(line[s] for s in stages), 2)
    print(said := json.dumps(line))
    if args.out:
        with open(args.out, "a") as file:
            file.write(said + "\n")
    return 1 if "failed" in line or "left" in line else 0


if __name__ == "__main__":
    sys.exit(main())
