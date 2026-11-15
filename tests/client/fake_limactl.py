"""Stands in for limactl on PATH. Like Lima, it quotes each word after the
instance's name and hands the line to the guest's shell."""

import json
import os
import shlex
import subprocess
import sys

with open(
    os.path.join(os.path.dirname(os.environ["FAKE_SSH_LOG"]), "lima.log"), "a"
) as log:
    print(json.dumps(sys.argv[1:]), file=log)
words = sys.argv[sys.argv.index("hostbox") + 1 :]
there = {"HOME": os.environ["FAKE_SSH_HOME"], "HOSTBOX_URL": os.environ["FAKE_SSH_URL"]}
there["PATH"] = f"{os.environ['FAKE_SSH_BIN']}:/usr/bin:/bin"
line = f"cd / ; exec {shlex.join(words)}"
sys.exit(subprocess.run(["/bin/sh", "-c", line], env=there).returncode)
