"""Stands in for limactl on PATH. Like Lima, it quotes each word after the
instance's name and hands the line to the guest's shell."""

import json
import os
import shlex
import subprocess
import sys
from urllib.parse import urlsplit

from hostbox.host.mac import LOOPBACK, MADE, PORT

with open(
    os.path.join(os.path.dirname(os.environ["FAKE_SSH_LOG"]), "lima.log"), "a"
) as log:
    print(json.dumps(sys.argv[1:]), file=log)
if sys.argv[1:2] == ["list"]:
    status = os.environ.get("FAKE_LIMA_STATUS", "Running")
    vm = {"name": "hostbox", "status": status, "config": {"message": MADE}}
    forwarded = urlsplit(os.environ["FAKE_SSH_URL"]).port
    rule = LOOPBACK | {"guestPort": PORT, "hostPort": forwarded}
    vm["config"]["portForwards"] = [rule]
    sys.exit(print(json.dumps(vm)))
words = sys.argv[sys.argv.index("hostbox") + 1 :]
if words == ["cat", "/etc/ssh/ssh_host_ed25519_key.pub"]:
    sys.exit(print(f"{os.environ['FAKE_LIMA_KEY']} root@lima"))
if words[:3] == ["sudo", "sh", "-c"]:  # Root's own steps in the guest: logged only.
    sys.exit(0)
if "--owner" in words and "FAKE_LIMA_OLD" in os.environ:
    sys.exit("hostbox: error: unrecognized arguments: --owner")
there = {"HOME": os.environ["FAKE_SSH_HOME"], "HOSTBOX_URL": os.environ["FAKE_SSH_URL"]}
there["PATH"] = f"{os.environ['FAKE_SSH_BIN']}:/usr/bin:/bin"
line = f"cd / ; exec {shlex.join(words)}"
sys.exit(subprocess.run(["/bin/sh", "-c", line], env=there).returncode)
