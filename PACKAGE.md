# hostbox

hostbox gives an AI agent a Linux machine with a persistent disk on a host you own. An agent drives it over MCP, and you drive it from the command line, HTTP, or a dashboard.

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

## What this package is

The package includes both the client and the server dependencies.

- **The client.** Use the CLI over SSH, HTTPS, or loopback. The CLI can expose these controls as MCP tools. The SSH trial below is CLI-only. Do not start MCP for the trial. A bare `hostbox mcp` in your usual shell can reach your regular profile’s default host.
- **A stand-in host.** `hostbox up --runtime fake` runs the real server with pretend machines. It needs no Docker, no root, and no Linux. Use it to try the commands or to test your own client. The fake runtime simulates a small set of shell commands. It provides no isolation.

A host with real machines, on Docker or Firecracker, comes from [a release or a source checkout](https://github.com/hwennnn/hostbox#install). Pass a release tarball to `hostbox host install --from`. The wheel omits the templates and guest kernel. Building the supplied templates or reading benchmark targets from `docs/slo.md` requires a checkout.

Use Python 3.13 on macOS or Linux.

## Install

There is no published release yet. From the root of a [verified checkout](https://github.com/hwennnn/hostbox/blob/main/SETUP.md#check-the-source), use a fresh Bash with uv and Python 3.13. Keep this shell open for the example.

```sh
uv sync --locked && export PATH="$PWD/.venv/bin:$PATH" &&
test "$(command -v hostbox)" = "$PWD/.venv/bin/hostbox" && hostbox --version
```

Stop if any step fails. If you already installed the matching wheel in a private virtual environment, activate it instead.

## Try it with no host

Run this block with Python 3.13 and `hostbox` on your PATH. It starts a private fake server on a free loopback port, prints `hello`, then stops that process and discards its temporary files. It ignores saved hosts and connection settings.

```sh
python3 -I - <<'PY'
import fcntl
import http.client
import json
import signal
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

def healthy(url):
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", url)
    if not match or int(match[1]) > 65535:
        raise SystemExit("Unexpected server address")
    conn = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=0.5)
    try:
        conn.request("GET", "/healthz")
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit("Unexpected health response")
        data = json.loads(response.read(4096))
        return data.get("service") == "hostboxd" and data.get("status") == "ok"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()

def timed_out(*_):
    raise SystemExit("Fake server timed out")

with tempfile.TemporaryDirectory() as home:
    env = dict(PATH=os.environ["PATH"], HOME=home, HOSTBOX_PORT="0",
               HOSTBOX_CONFIG_DIR=home, HOSTBOX_DATA_DIR=home, HOSTBOX_RUN_DIR=home)
    server = subprocess.Popen(["hostbox", "up", "--runtime", "fake"], env=env)
    try:
        root = Path(home)
        info = root.stat()

        def owned(url):
            if server.poll() is not None:
                raise SystemExit("Fake server exited")
            expected = f"{info.st_dev} {info.st_ino} {server.pid} {url}"
            if (root / "hostboxd.identity").read_text() != expected:
                raise SystemExit("Unexpected daemon identity")
            with (root / "hostboxd.pid").open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if lock.read() == str(server.pid):
                        return True
            raise SystemExit("Lost daemon lock")

        signal.signal(signal.SIGALRM, timed_out)
        signal.alarm(15)
        address = root / "hostboxd.url"
        while server.poll() is None:
            if address.exists() and (url := address.read_text()) and owned(url):
                if healthy(url) and owned(url):
                    break
            time.sleep(0.1)
        else:
            raise SystemExit("Fake server failed to start")
        signal.alarm(0)
        env["HOSTBOX_URL"] = url

        def read(command):
            owned(url)
            output = subprocess.check_output(["hostbox", command, "--json"],
                                             env=env, timeout=30)
            return json.loads(output)

        kind = read("status")["host"]["runtime"]["kind"]
        if kind != "fake" or server.poll() is not None:
            raise SystemExit("Expected our fake server")
        machine = read("create")["id"]
        owned(url)
        subprocess.run(["hostbox", "exec", machine, "--", "echo", "hello"],
                       env=env, check=True, timeout=30)
    finally:
        signal.alarm(0)
        server.terminate()
        try:
            server.wait(timeout=15)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
PY
```

## Use a real host

**Pairing can revoke an existing owner credential when it reuses a saved name, even on the same install.** Keep the fresh private profile below. Never point it at your usual home or reuse an old profile. Pairing saves an agent token and changes the default inside that directory. Keep the directory private, including after a failure.

Before pairing, arrange a window with the owner when nobody else will issue tokens or pair. On the intended server, the owner must clear inherited hostbox settings and run `hostbox token ls --host . --json` with local administrator access. Keep the list of token IDs private for comparison. If the owner cannot isolate and record this pairing, stop here.

Replace `ssh://you@your-server` with a trusted SSH login and address. The login needs SSH forwarding and permission to run `sudo hostbox pair --host=.` there. Run this in a terminal for password prompts. Never put a password or token in the address.

```sh
python3 -I -c '
import json, os, subprocess, tempfile
from pathlib import Path

target = "ssh://you@your-server"
profile = tempfile.mkdtemp(prefix="hostbox-trial-", dir=Path.home())
print("Private profile:", profile, flush=True)
env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
env["HOME"] = profile

def read(*args):
    data = subprocess.check_output(["hostbox", *args, "--json"], env=env, timeout=120)
    return json.loads(data)

paired = read("connect", target, "--name", "trial")
if paired["address"] != target or paired["name"] != "trial":
    raise SystemExit("Unexpected pairing result")
saved = read("hosts", "ls")["hosts"]
if [h["address"] for h in saved if h["name"] == "trial"] != [target]:
    raise SystemExit("Check the saved host before continuing")
print("Paired as trial", flush=True)
raise SystemExit(subprocess.call(
    ["hostbox", "run", "--host", "trial", "--", "echo", "hello"], env=env, timeout=180))
'
```

Expect `Paired as trial` and `hello`. The supervisor allows two minutes each for pairing and listing, then three minutes for the task. A local timeout or interruption can leave remote work running. Stop and reconcile before retrying. Do not pair again to check.

In a fresh shell, clear inherited hostbox settings. Replace `PROFILE` with the printed private directory and run `HOME="PROFILE" hostbox hosts ls`. Check that `trial` still names the exact SSH address. If it is missing or different, stop and have the owner check the intended server. Otherwise run `HOME="PROFILE" hostbox ls --host trial`. The task requests expiry after six minutes and tries to delete its machine by ID. If it remains, verify the exact ID belongs to this attempt before using `HOME="PROFILE" hostbox rm --host trial ID`. If uncertain, ask the owner to reconcile it. Never delete by name.

**Identify the server token before revoking it.** `trial` is a local alias. The server assigns a name beginning with `paired-` and a separate ID beginning with `tok_`. The pairing response omits that ID. Have the owner repeat the same listing immediately after the attempt and compare IDs with the baseline. Require a confirmed successful pairing and exactly one new ID, with a `paired-` name, scope `own`, `revokedAt` null and `createdAt` in the agreed window. If another issuance was possible, a list is missing or anything is uncertain, stop. Never guess from a name or timestamp.

After reconciling the machines, the owner can run `hostbox token revoke --host . TOKEN_ID` on that same server with the confirmed full ID. Repeat the listing and check that this ID has a `revokedAt` timestamp. Keep the private profile until reconciliation is complete. Removing it alone does not revoke the token.

## Limits

- **On Docker, machines share the host's kernel.** That is not a sandbox for code you do not trust. On Firecracker each machine has a kernel of its own, and that isolation has not been tested on bare metal.
- **An agent that holds a token can call every tool the token allows.** hostbox does not stop a prompt injection.
- The API may change before the first stable release.

[Security](https://github.com/hwennnn/hostbox/blob/main/docs/spec/security.md) has the threat model and every known gap.

## More

- [Documentation](https://hwennnn.github.io/hostbox/)
- [Source](https://github.com/hwennnn/hostbox) and [issues](https://github.com/hwennnn/hostbox/issues)
- `hostbox-sdk` is the Python client library, on `httpx` alone.

Apache-2.0. See [LICENSE](https://github.com/hwennnn/hostbox/blob/main/LICENSE).
