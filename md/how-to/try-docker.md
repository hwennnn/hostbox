# Run a local Docker trial

This trial builds the base image, starts a local Docker-backed daemon and runs one command. Use a fresh Mac or Linux machine with no hostbox installation, VM, saved hosts or other Docker work. Start a fresh Bash at the [checked source](/hostbox/setup/#check-the-source) with [uv](https://docs.astral.sh/uv/) and Python 3.13 (uv can supply it). Confirm Docker points to your local engine. This trial needs no pairing.

```bash
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT &&
unset HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE UV_PROJECT_ENVIRONMENT started &&
test ! -e /etc/hostbox && test ! -e /opt/hostbox && test ! -e /var/lib/hostbox &&
test ! -e "$HOME/.hostbox" && test ! -e .venv && test ! -L .venv && docker version &&
uv sync --locked && test -x .venv/bin/hostbox &&
.venv/bin/hostbox template build base &&
started=$(HOSTBOX_PORT=0 .venv/bin/hostbox up --runtime docker --detach --json) &&
echo 'Trial started'
```

Only after `Trial started`, in the same shell, check the recorded lock, PID and loopback address before each command. Expect `hello`. If any check fails, stop and keep the state for inspection.

```bash
trial_endpoint() {
  .venv/bin/python -c '
import json, sys
from hostbox.client.client import daemon_identity
from hostbox.dirs import dirs
start = json.loads(sys.argv[1])
live = daemon_identity(dirs())
if not live or live[:2] != (start["url"], start["pid"]):
    sys.exit("Trial changed")
print(live[0])' "$started"
}
test -z "$HOSTBOX_HOST$HOSTBOX_URL$HOSTBOX_TOKEN$HOSTBOX_CONFIG_DIR$HOSTBOX_RUN_DIR$HOSTBOX_DATA_DIR" &&
test -n "$started" && endpoint=$(trial_endpoint) && test -n "$endpoint" &&
HOSTBOX_URL="$endpoint" .venv/bin/hostbox run --host . -- echo hello &&
again=$(trial_endpoint) && test "$again" = "$endpoint" &&
HOSTBOX_URL="$endpoint" .venv/bin/hostbox down
```

This stops the trial daemon. Its files and Docker images remain. For a persistent installation, see [Set up a host](/hostbox/setup/).
