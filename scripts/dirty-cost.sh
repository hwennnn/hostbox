#!/bin/bash
# What hostbox's dirty limits cost a neighbour's writes on this Linux host, as an A/B:
# A is the kernel's ratios, vm.dirty_ratio 20 and vm.dirty_background_ratio 10, and B
# hostbox's vm.dirty_bytes 64 MiB and vm.dirty_background_bytes 16 MiB. Run each step
# as a user with passwordless sudo, on a host whose Docker engine may hold other work:
# it makes only files under DIR and the container and volume dirty-cost-pg, labelled.
#   up: refuses a container or volume dirty-cost-pg already there, pulls postgres:17
#     where the engine lacks it, and starts dirty-cost-pg on a volume of its own, both
#     labelled hostbox.dirty-cost=1, with checkpoint_timeout=30s and synchronous_commit=off.
#   round [MACHINE]: one run of each workload under A and B, each first in turn, after
#     the caches are dropped: pgbench at scale 50, made again, with 8 clients for 60 s
#     after 10 s of warm-up, and a buffered writer of 2 GiB files, each with fsync, for
#     60 s. MACHINE names a hostbox machine that then writes 1 GiB files through fsync,
#     in a job left running until the machine goes. It refuses unless the labelled
#     dirty-cost-pg runs and each limit is set one way, in bytes or as a ratio, puts
#     back the four values on every exit, and appends to DIR/runs.jsonl only when
#     each run measured a number.
#   report: the median and range of each number, per setting and flood.
#   down: removes dirty-cost-pg and its volume where they carry the label, the image
#     where up pulled it, and the files up and round made under DIR.
set -euo pipefail
dir=${DIR:-/tmp/dirty-cost}
pg=dirty-cost-pg image=postgres:17 label=hostbox.dirty-cost=1
labels='{{index .Config.Labels "hostbox.dirty-cost"}}'
keys=(vm.dirty_bytes vm.dirty_background_bytes vm.dirty_ratio vm.dirty_background_ratio)
fail() {
    echo "dirty-cost: $1" >&2
    exit 1
}
psql() { sudo docker exec "$pg" "$@" 2>"$dir/said" || fail "docker exec $pg $1 failed: $(tail -3 "$dir/said")"; }
is() { [ "$(sudo docker "$1" inspect -f "$2" "$pg" 2>/dev/null)" = "$3" ]; }
values() { sysctl -n "${keys[@]}" | paste -sd' ' -; }
set_to() {
    case "$1" in
    A) sudo sysctl -q -w vm.dirty_ratio=20 vm.dirty_background_ratio=10 ;;
    B) sudo sysctl -q -w vm.dirty_bytes=$((64 << 20)) vm.dirty_background_bytes=$((16 << 20)) ;;
    esac
}
by_kind() { if [ "$1" != 0 ]; then sudo sysctl -q -w "vm.dirty_${3:-}bytes=$1"; else sudo sysctl -q -w "vm.dirty_${3:-}ratio=$2"; fi; }
put_back() {
    local status=$?
    set +e
    read -r bytes background ratio background_ratio <<<"$found"
    by_kind "$bytes" "$ratio"
    by_kind "$background" "$background_ratio" background_
    [ "$(values)" = "$found" ] || fail "${keys[*]} are $(values), not $found as found: sudo sysctl -w them"
    [ "$status" = 0 ] || fail "the round did not finish, so it appended nothing to $dir/runs.jsonl, and put back $found"
}
calm() { sync && sudo sysctl -q -w vm.drop_caches=3; }
flooded() { sudo hostbox exec "$flood" 'cat /data/done 2>/dev/null | wc -l'; }
bench() {
    psql pgbench -U postgres -i -q -s 50 postgres
    calm
    psql pgbench -U postgres -c 8 -j 4 -T 10 postgres >/dev/null
    psql sh -c 'rm -f /tmp/pgl*'
    tps=$(psql pgbench -U postgres -c 8 -j 4 -T 60 -l --sampling-rate=0.1 \
        --log-prefix=/tmp/pgl postgres | sed -n 's/^tps = \([0-9.]*\) .*/\1/p')
    said=$(psql sh -c 'cat /tmp/pgl*' | awk '{print $3 / 1000}' | sort -n | awk -v tps="$tps" '
        { v[NR] = $1 } END { if (!NR) exit 1; printf "\"tps\": %s, \"p95_ms\": %.2f, \"p99_ms\": %.2f",
            tps, v[int(NR * 0.95)], v[int(NR * 0.99)] }') || fail "pgbench logged no transactions"
}
WRITER='
import json, os, sys, time
block, files, writes, syncs, began = os.urandom(2**20), 0, [], [], time.monotonic()
while time.monotonic() - began < 60:
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    for _ in range(2048):
        at = time.monotonic(); os.write(fd, block); writes.append(time.monotonic() - at)
    at = time.monotonic(); os.fsync(fd); syncs.append(time.monotonic() - at)
    os.close(fd); os.unlink(sys.argv[1]); files += 1
took = time.monotonic() - began
print(f"\"mib_s\": {files * 2048 / took:.1f}, \"longest_write_ms\": {max(writes) * 1000:.1f}, "
      f"\"longest_fsync_ms\": {max(syncs) * 1000:.1f}")'
run() {
    set_to "$1"
    [ -z "$flood" ] || before=$(flooded)
    case "$2" in
    pgbench) bench ;;
    writer)
        calm
        said=$(python3 -c "$WRITER" "$dir/written")
        ;;
    esac
    if [ -n "$flood" ]; then
        after=$(flooded)
        [ "$((after - before))" -gt 0 ] || fail "$flood wrote no file during $2 under $1, so this is no flooded run"
        said="$said, \"flood_files\": $((after - before))"
    fi
    line="{\"setting\": \"$1\", \"workload\": \"$2\", \"flood\": \"${flood:+yes}\", $said}"
    python3 -c 'import json, sys; run = json.loads(sys.argv[1]); sys.exit(not all(
        type(v) in (int, float) for k, v in run.items() if k not in ("setting", "workload", "flood")))' \
        "$line" 2>/dev/null || fail "$2 under $1 measured no number: $line"
    echo "$line" | tee -a "$dir/round"
}
case "${1:-}" in
up)
    for kind in container volume; do
        ! sudo docker "$kind" inspect "$pg" >/dev/null 2>&1 ||
            fail "a $kind $pg is there already, so up changed nothing: run down if up made it"
    done
    mkdir -p "$dir"
    [ ! -e "$dir/pulled" ] || fail "$dir/pulled is there already, so up changed nothing: use another DIR"
    sudo docker image inspect "$image" >/dev/null 2>&1 || {
        sudo docker pull -q "$image" >/dev/null
        touch "$dir/pulled"
    }
    sudo docker volume create --label "$label" "$pg" >/dev/null
    sudo docker run -d --name "$pg" --label "$label" -e POSTGRES_HOST_AUTH_METHOD=trust \
        -v "$pg:/var/lib/postgresql/data" "$image" -c checkpoint_timeout=30s -c synchronous_commit=off >/dev/null
    for _ in $(seq 60); do sudo docker exec "$pg" pg_isready -q -U postgres && exit 0; sleep 1; done
    fail "$pg did not answer in 60 s: $(sudo docker logs --tail 5 "$pg" 2>&1)"
    ;;
round)
    flood=${2:-}
    is container "{{.State.Running}} $labels" "true 1" ||
        fail "no container $pg labelled $label runs, so round changed nothing: run up first"
    mkdir -p "$dir"
    found=$(values)
    one='^(0 [1-9][0-9]*|[1-9][0-9]* 0)$'
    read -r bytes background ratio background_ratio <<<"$found"
    [[ "$bytes $ratio" =~ $one && "$background $background_ratio" =~ $one ]] ||
        fail "${keys[*]} are $found, and round puts back only a limit set in bytes or as a ratio, so it changed nothing"
    rm -f "$dir/round"
    trap put_back EXIT && trap 'exit 130' INT && trap 'exit 143' TERM
    done=0 order=(A B)
    [ ! -e "$dir/runs.jsonl" ] || done=$(wc -l <"$dir/runs.jsonl")
    [ $((done / 4 % 2)) = 0 ] || order=(B A)
    if [ -n "$flood" ] && ! sudo hostbox jobs ls "$flood" | grep running >/dev/null; then
        sudo hostbox jobs start "$flood" 'while :; do dd if=/dev/zero of=/data/flood \
bs=1M count=1024 conv=fsync status=none; echo flood >> /data/done; done' >/dev/null
    fi
    for workload in pgbench writer; do
        run "${order[0]}" $workload
        run "${order[1]}" $workload
    done
    cat "$dir/round" >>"$dir/runs.jsonl"
    rm "$dir/round"
    ;;
report)
    python3 - "$dir/runs.jsonl" <<'EOF'
import json, statistics, sys
runs = [json.loads(line) for line in open(sys.argv[1])]
for key in sorted({(r["workload"], r["flood"], r["setting"]) for r in runs}):
    same = [r for r in runs if (r["workload"], r["flood"], r["setting"]) == key]
    said = ", ".join(
        f"{name} {statistics.median(r[name] for r in same):g} "
        f"({min(r[name] for r in same):g} to {max(r[name] for r in same):g})"
        for name in same[0] if name not in ("setting", "workload", "flood"))
    print(f"{key[0]}{' flooded' if key[1] else ''} {key[2]}, {len(same)} runs: {said}")
EOF
    ;;
down)
    leaves="if there is one, as it does not carry $label"
    is container "$labels" 1 && sudo docker rm -f "$pg" >/dev/null || echo "dirty-cost: down leaves the container $pg, $leaves"
    is volume "${labels/.Config/}" 1 && sudo docker volume rm "$pg" >/dev/null || echo "dirty-cost: down leaves the volume $pg, $leaves"
    [ ! -e "$dir/pulled" ] || sudo docker image rm "$image" >/dev/null || echo "dirty-cost: docker kept $image"
    rm -f "$dir/pulled"
    [ ! -d "$dir" ] || rmdir "$dir" 2>/dev/null || echo "dirty-cost: the runs and other files stay in $dir"
    ;;
*) fail "say a step: up, round [MACHINE], report, or down" ;;
esac
