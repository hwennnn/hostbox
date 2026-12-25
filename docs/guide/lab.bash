# Source once in a fresh Bash at the root of a checkout after uv sync.
[[ -x .venv/bin/hostbox && ! ${LAB_DIR+x} ]] || return 1
LAB_DIR=$(mktemp -d "${TMPDIR:-/tmp}/hostbox.XXXXXXXX") || return 1
readonly LAB_DIR
export NO_PROXY="127.0.0.1,localhost,${NO_PROXY:-}" no_proxy="127.0.0.1,localhost,${no_proxy:-}"
lab_env=(env -u HOSTBOX_URL -u HOSTBOX_HOST -u HOSTBOX_TOKEN HOME="$LAB_DIR"
         HOSTBOX_CONFIG_DIR="$LAB_DIR" HOSTBOX_DATA_DIR="$LAB_DIR"
         HOSTBOX_RUN_DIR="$LAB_DIR" HOSTBOX_PORT=0)
lab_pid=
LAB=
echo "Lab files: $LAB_DIR"

lab-job() {
    local running stopped
    [[ $lab_pid =~ ^[1-9][0-9]*$ ]] || return 1
    running=$(jobs -pr) && stopped=$(jobs -ps) || return 1
    local pid
    for pid in $running $stopped; do
        [[ $pid == "$lab_pid" ]] && return 0
    done
    return 1
}

lab-owned() {
    lab-job &&
        .venv/bin/python -c '
from pathlib import Path
from sys import argv, exit
from hostbox.lock import holder
exit(holder(Path(argv[1])) != int(argv[2]))' "$LAB_DIR/hostboxd.pid" "$lab_pid"
}

hostbox-lab() {
    [[ -n $LAB && -n $lab_pid ]] || return 1
    "${lab_env[@]}" HOSTBOX_URL="$LAB" .venv/bin/hostbox "$@"
}

lab-ready() {
    "${lab_env[@]}" .venv/bin/python - "$lab_pid" <<'PYTHON'
import http.client
import json
import re
import signal
import sys
import time
from hostbox.client.client import daemon_identity
from hostbox.dirs import dirs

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

signal.alarm(15)
where = dirs()
pid = int(sys.argv[1])
while True:
    identity = daemon_identity(where)
    if identity and identity[1] == pid and (where.run / "hostboxd.identity").is_file():
        url = identity[0]
        if healthy(url) and daemon_identity(where) == identity:
            print(url)
            break
    time.sleep(0.1)
PYTHON
}

lab-start() {
    local url
    [[ -z $lab_pid && -d $LAB_DIR ]] || return 1
    LAB=
    rm -f -- "$LAB_DIR/hostboxd.url" "$LAB_DIR/hostboxd.identity" || return 1
    "${lab_env[@]}" .venv/bin/hostbox up --runtime fake >"$LAB_DIR/log" 2>&1 &
    lab_pid=$!
    if url=$(lab-ready) && lab-owned; then
        LAB=$url
        echo "hostboxd running on $LAB"
        return 0
    fi
    echo "Check $LAB_DIR/log. Keep the directory." >&2
    # Startup may fail before the child has acquired the daemon lock.
    if lab-job; then
        kill -KILL "$lab_pid" 2>/dev/null || :
    fi
    lab-reap failed || echo "Could not confirm shutdown of $lab_pid" >&2
    return 1
}

# A stopped job or interrupted wait is not proof of exit.
lab-reap() {
    local i status=0
    [[ $lab_pid =~ ^[1-9][0-9]*$ ]] || return 1
    for ((i=0; i<50; i++)); do
        kill -0 "$lab_pid" 2>/dev/null || break
        sleep 0.1
    done
    kill -0 "$lab_pid" 2>/dev/null && return 1
    wait "$lab_pid" || status=$?
    [[ $status != 127 ]] || return 1
    case "$1:$status" in
        failed:*|crash:137|stop:0|stop:143) ;;
        *) return 1 ;;
    esac
    lab_pid=
    LAB=
}

lab-crash() {
    lab-owned && kill -KILL "$lab_pid" && lab-reap crash
}

lab-stop() {
    lab-owned && hostbox-lab down --keep && lab-reap stop
}

lab-finish() {
    lab-stop && rm -rf -- "${LAB_DIR:?}"
}
