"""Stands in for ssh on PATH, so no test ever runs the real one."""

import io
import json
import os
import socket
import stat
import subprocess
import sys
from threading import Thread
from urllib.parse import urlsplit

from tunnel_relay import Received, relay

argv = sys.argv[1:]
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    stdin = os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev
    drained = stat.S_ISREG(os.fstat(2).st_mode)
    said = {"argv": argv, "pid": os.getpid(), "quiet": stdin, "drained": drained}
    known = [x.partition("=")[2] for x in argv if x.startswith("UserKnownHostsFile=")]
    if known:
        with open(known[0]) as pinned:
            said["known"] = pinned.read()
    print(json.dumps(said), file=log)
if "FAKE_SSH_LEAVES" in os.environ:
    sys.exit(0)
gone = os.environ.get("FAKE_SSH_GONE")
if gone and gone in argv:
    os.environ["FAKE_SSH_REFUSES"] = f"ssh: connect to host {gone}: No route to host"
# Like ssh given a known_hosts and StrictHostKeyChecking=yes: the key that answers
# a Mac's virtual machine, its own unless another holds the port, must be the pin.
if "known" in said and "StrictHostKeyChecking=yes" in argv:
    shown = os.environ.get("FAKE_SSH_HOST_KEY") or os.environ["FAKE_LIMA_KEY"]
    if said["known"].split(" ", 1)[1].strip() != shown:
        os.environ["FAKE_SSH_REFUSES"] = "Host key verification failed."
if refusal := os.environ.get("FAKE_SSH_REFUSES"):
    sys.exit(print(refusal, file=sys.stderr) or 255)
if "-N" not in argv:
    while argv[0].startswith("-"):
        argv = argv[2:] if argv[0] in ("-o", "-p") else argv[1:]
    url, home = os.environ["FAKE_SSH_URL"], os.environ["FAKE_SSH_HOME"]
    path = f"{os.environ['FAKE_SSH_BIN']}:/usr/bin:/bin"
    there = {"HOME": home, "HOSTBOX_URL": url, "PATH": path}
    if "FAKE_SSH_QUIET" not in os.environ:
        print("Welcome to the host")
    # Like sshd: the words after the destination are joined and given to a shell.
    shell = ["/bin/sh", "-c", " ".join(argv[1:])]
    done = subprocess.run(shell, env=there, capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    sys.stderr.write(done.stderr)
    sys.exit(done.returncode)


def pump(source, sink, named=None):
    # Real ssh reaches hostboxd on 8817; this one serves a port of its own.
    if named:
        relay(io.BufferedReader(Received(source)), sink.sendall, named)
    while data := source.recv(65536):
        sink.sendall(data)
    sink.close()


listener = socket.socket(socket.AF_UNIX)
listener.bind(argv[argv.index("-L") + 1].rsplit(":", 2)[0])
listener.listen()
hostboxd = urlsplit(os.environ["FAKE_SSH_URL"])
while True:
    near, _ = listener.accept()
    far = socket.create_connection((hostboxd.hostname, hostboxd.port))
    named = f"Host: {hostboxd.netloc}\r".encode()
    Thread(target=pump, args=(near, far, named), daemon=True).start()
    Thread(target=pump, args=(far, near), daemon=True).start()
