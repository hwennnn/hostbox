"""Stands in for ssh on PATH, so no test ever runs the real one."""

import json
import os
import socket
import stat
import subprocess
import sys
from threading import Thread
from urllib.parse import urlsplit

argv = sys.argv[1:]
with open(os.environ["FAKE_SSH_LOG"], "a") as log:
    stdin = os.fstat(0).st_rdev == os.stat(os.devnull).st_rdev
    drained = stat.S_ISREG(os.fstat(2).st_mode)
    said = {"argv": argv, "pid": os.getpid(), "quiet": stdin, "drained": drained}
    print(json.dumps(said), file=log)
if refusal := os.environ.get("FAKE_SSH_REFUSES"):
    sys.exit(print(refusal, file=sys.stderr) or 255)
if "-N" not in argv:
    url, home = os.environ["FAKE_SSH_URL"], os.environ["FAKE_SSH_HOME"]
    there = {"HOME": home, "HOSTBOX_URL": url}
    print("Welcome to the host")
    pair = [sys.executable, "-m", "hostbox", "pair"]
    done = subprocess.run(pair, env=there, capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    sys.exit(done.returncode)


def pump(source, sink):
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
    Thread(target=pump, args=(near, far), daemon=True).start()
    Thread(target=pump, args=(far, near), daemon=True).start()
