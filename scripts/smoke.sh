#!/usr/bin/env bash
# Usage: scripts/smoke.sh [docker|fake] [rounds]
# Create, exec, delete, on a hostboxd of its own, and then check nothing is left.
set -u

runtime=${1:-docker}
rounds=${2:-20}
cd "$(dirname "$0")/.." || exit 1
home=$(mktemp -d)
trap 'rm -rf "$home"' EXIT
export HOSTBOX_CONFIG_DIR=$home HOSTBOX_DATA_DIR=$home HOSTBOX_RUN_DIR=$home
export HOSTBOX_PORT=${HOSTBOX_PORT:-0}
unset HOSTBOX_TOKEN HOSTBOX_URL

hostbox() { uv run hostbox "$@"; }

install_id() {
    uv run python -c 'import sys
from pathlib import Path
from hostbox.store.store import Store
print(Store(Path(sys.argv[1])).meta.install_id)' "$home/hostbox.sqlite3"
}

docker_objects() {
    docker "$@" --filter "label=hostbox.install=$install"
}

finish() {
    hostbox down >/dev/null
    if [ "$runtime" = docker ] && [ -n "$install" ]; then
        docker_objects ps -aq | xargs -r docker rm -f >/dev/null
        docker_objects volume ls -q | xargs -r docker volume rm >/dev/null
    fi
    rm -rf "$home"
}

round() {
    local name=smoke-$1 said status
    hostbox create --name "$name" >/dev/null || return 1
    said=$(hostbox exec "$name" -- echo "round $1")
    status=$?
    hostbox rm "$name" --yes >/dev/null || return 1
    [ "$status" -eq 0 ] && [ "$said" = "round $1" ]
}

nothing_left() {
    hostbox ls | grep -q '^No machines' || return 1
    [ "$runtime" != docker ] && return 0
    local containers volumes
    containers=$(docker_objects ps -aq) || return 1
    volumes=$(docker_objects volume ls -q) || return 1
    [ -z "$containers$volumes" ]
}

if [ "$runtime" = docker ]; then
    hostbox template build base >/dev/null || exit 1
fi
hostbox up --runtime "$runtime" --detach >/dev/null || exit 1
HOSTBOX_URL=$(cat "$home/hostboxd.url")
export HOSTBOX_URL
install=""
trap finish EXIT
install=$(install_id)
[ -n "$install" ] || exit 1

passed=0
for number in $(seq "$rounds"); do
    if round "$number"; then
        passed=$((passed + 1))
    else
        echo "smoke: round $number failed" >&2
    fi
done
echo "smoke: $passed of $rounds passed on $runtime"
[ "$passed" -eq "$rounds" ] && nothing_left
