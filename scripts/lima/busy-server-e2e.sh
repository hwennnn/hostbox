#!/bin/sh
# The rehearsal of an install on a busy server, from this Mac: up, a reboot, snapshot A,
# both releases built in the VM, doctor, install, the journey with --keep, the panel's
# prune, a reboot, the journey again, an upgrade, purge, snapshot B against A, down.
# A prober asks the neighbours' port every 200 ms and judges each phase.
# --control NAME breaks one thing on purpose, and the run must then fail:
#   upgrade-fails  the upgrade command is one that exits 37
#   purge-leaves   a file is left in /etc after purge, before snapshot B
#   port-down      the neighbours' proxy is stopped for 3 s in the journey phase
# usage: scripts/lima/busy-server-e2e.sh VM [POOL_GIB] [--control NAME]
set -u

vm=$1 pool=10 control=""
shift
while [ $# -gt 0 ]; do case "$1" in --control) control=$2 && shift ;; *) pool=$1 ;; esac; shift; done
case "$control" in "" | upgrade-fails | purge-leaves | port-down) ;; *) echo "no control $control" >&2 && exit 2 ;; esac
cd "$(dirname "$0")/../.." || exit 1
out=$PWD/out/busy-server
config=$HOME/.lima/$vm/ssh.config
target=lima-$vm
status=0 prober=""
# down removes only the rehearsal that this run's up made.
run=e2e-$(date +%Y%m%d-%H%M%S)-$$
# Both names carry the run id, so nothing here can be another's.
dir=busy-$run left=/etc/busy-control-left-$run copied=""

say() { echo "== $(date +%H:%M:%S) $*"; }
in_vm() { limactl shell --workdir / "$vm" bash -lc "cd ~/$dir && $*"; }
phase() {
    echo "$(now) $1 start" >>"$out/probe.log"
    echo "$1" >"$out/phase.new" && mv "$out/phase.new" "$out/phase" && say "phase $1"
}
failed() { echo "FAILED $1" && echo "$1" >>"$out/failures" && status=1; }
journey() { PATH="$out/venv/bin:$PATH" sh scripts/journey.sh --ssh-config "$config" "$@" "$target"; }
neighbours() {
    scripts/lima/busy-server.sh "$vm" neighbours ||
        failed "neighbours after $(cat "$out/phase" 2>/dev/null || echo 'up and a reboot')"
}
now() { perl -MTime::HiRes=time -e 'printf "%.2f", time'; }

probe() {
    address=$(limactl shell "$vm" hostname -I | cut -d' ' -f1)
    socket=$out/probe.sock tunnel=""
    while [ -e "$out/phase" ]; do
        if [ -z "$tunnel" ] || ! kill -0 "$tunnel" 2>/dev/null; then
            rm -f "$socket"
            ssh -F "$config" -o ControlMaster=no -o ControlPath=none -o ConnectTimeout=2 \
                -N -L "$socket:$address:80" "$target" 2>/dev/null &
            tunnel=$!
            for _ in $(seq 30); do [ -S "$socket" ] && break; sleep 0.1; done
        fi
        case "$(curl -s -m 1 --unix-socket "$socket" http://neighbour/ 2>/dev/null)" in
        *neighbour-ok*) got=ok ;;
        *) got=failed ;;
        esac
        name=$(cat "$out/phase" 2>/dev/null) || break
        echo "$(now) $name $got" >>"$out/probe.log"
        sleep 0.2
    done
    kill "$tunnel" 2>/dev/null
}

# An outage runs from the last answer, or the phase's start, to the next answer, or the
# phase's end. 1 s is a guess at what a visitor of the neighbours' site would not notice.
judge_probe() {
    say "prober: a phase fails on any failed request or an outage over 1.0 s; reboot is exempt, as the VM is down"
    echo "$(now) end start" >>"$out/probe.log"
    awk -v limit=1.0 'function shut(t) { if (p != "") { g = t - last[p]; if (g > gap[p]) gap[p] = g } }
        $3 == "start" { shut($1); p = $2 == "end" ? "" : $2; if (p != "") { order[++k] = p; last[p] = $1 }; next }
        !($2 in last) { next }
        { n[$2]++ }
        $3 == "ok" { g = $1 - last[$2]; if (g > gap[$2]) gap[$2] = g; last[$2] = $1; next }
        { bad[$2]++ }
        END { for (i = 1; i <= k; i++) { q = order[i]
                v = q == "reboot" ? "exempt" : (bad[q] > 0 || gap[q] > limit) ? "FAILED" : "ok"
                if (v == "FAILED") out = out " " q
                printf "%-7s %-8s %5d requests, %4d failed, longest outage %5.1f s\n", v, q, n[q], bad[q], gap[q] }
            if (out != "") { print "the neighbours\047 port was out in:" out; exit 1 } }' "$out/probe.log" >"$out/probe.txt"
    probed=$?
    cat "$out/probe.txt"
    [ "$probed" = 0 ] || failed "the neighbours' port was out where it must answer (the prober's table)"
}

# Snapshot B may differ from A in these lines alone: a pattern for a diff line, ## its reason.
allowed() {
    cat <<'LIST'
^[<>] vm\.dirty_(background_)?(bytes|ratio) = [0-9]+$ ## the install sets the dirty limits, and purge says they stay until the next boot
^> hostbox:[0-9]+:[0-9]+$ ## purge keeps hostbox's guest uid row in /etc/subuid and /etc/subgid, as the spec says
^[<>] [0-9a-f]{64}  /etc/sub[ug]id-?$ ## the hashes of /etc/subuid, /etc/subgid, and their backups follow from that row
LIST
}
judge_diff() {
    say "A against B, before anything is put back"
    diff "$out/A" "$out/B" | tee "$out/A-B.diff"
    allowed | sed 's/ ## .*//' >"$out/allowed"
    grep '^[<>]' "$out/A-B.diff" | grep -v -E -f "$out/allowed" >"$out/unexpected"
    allowed | while IFS= read -r line; do
        echo "allowed: $(grep -c -E -e "${line%% ## *}" "$out/A-B.diff") lines, as ${line#* ## }"
    done
    [ -s "$out/unexpected" ] || { echo "B differs from A in the allowed lines alone" && return; }
    echo "not allowed:" && cat "$out/unexpected"
    failed "B differs from A in $(wc -l <"$out/unexpected" | tr -d ' ') lines that are not on the allowed list"
}

finish() {
    if [ -n "$prober" ]; then rm -f "$out/phase"; wait "$prober"; judge_probe; fi
    in_vm "[ ! -e /opt/hostbox ] || sudo hostbox host uninstall --purge --confirm \$(hostname)" ||
        failed "purge in finish"
    # Purge leaves hostbox's guest uid rows, as the spec says; the VM is shared, so they go.
    rows() { sed -n '/^== \/etc\/subuid/,/^== /p' "$1" 2>/dev/null | grep '^hostbox:'; }
    rows "$out/A" >"$out/rows.A"
    for row in $(rows "$out/B" | grep -vxF -f "$out/rows.A"); do
        say "removing $row from /etc/subuid and /etc/subgid"
        limactl shell "$vm" sudo sed -i "/^$row\$/d" /etc/subuid /etc/subgid
    done
    [ -z "$copied" ] || limactl shell "$vm" bash -c "sudo rm -rf ~/$dir $left"
    scripts/lima/busy-server.sh "$vm" down --run "$run" || failed "down"
    [ ! -s "$out/failures" ] || sed 's/^/FAILED /' "$out/failures"
    case "$status:$control" in *:) ;; 0:*) echo "control $control: the run PASSED, so it cannot see this fault" ;;
    *) echo "control $control: the run failed, as it must" ;; esac
    say "done, status $status"
    exit "$status"
}

rm -rf "$out" && mkdir -p "$out"
uv venv -q --python 3.13 "$out/venv" && uv pip install -q --python "$out/venv/bin/python" . || exit 1
limactl shell "$vm" test ! -e /opt/hostbox || { echo "hostbox is installed on $vm, and not by this run" && exit 1; }
say "up"
scripts/lima/busy-server.sh "$vm" up --run "$run" || { scripts/lima/busy-server.sh "$vm" down --run "$run"; exit 1; }
trap finish EXIT
trap 'failed "interrupted"; exit 130' INT TERM
reboot() {
    limactl stop "$vm" >/dev/null 2>&1 || limactl stop -f "$vm"
    limactl start "$vm" >/dev/null 2>&1 || failed "the VM did not start"
}
# A server has been up a while: its boot-time rules and settings are in A.
reboot
neighbours
scripts/lima/busy-server.sh "$vm" snapshot >"$out/A" && [ -s "$out/A" ] || { failed "snapshot A" && exit 1; }
echo warmup >"$out/phase"
probe &
prober=$!
for _ in $(seq 150); do grep -q ' warmup ok$' "$out/probe.log" 2>/dev/null && break; sleep 0.2; done
grep -q ' warmup ok$' "$out/probe.log" || { failed "the prober cannot reach the neighbours' port" && exit 1; }
phase build

git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf "$out/tree.tgz" -T - ||
    { failed "packing this checkout" && exit 1; }
copied=1
limactl shell "$vm" bash -c "mkdir ~/$dir ~/$dir/now && tar -xzf - -C ~/$dir/now &&
        cp -a ~/$dir/now ~/$dir/next" <"$out/tree.tgz" || { failed "copying this checkout to the VM" && exit 1; }
limactl shell --workdir / "$vm" bash -s "$dir" <<'EOF' || { failed "the release build" && exit 1; }
set -e
cd ~/"$1"/next
# A build moves the tag latest, and this one is put back after, as on a host that built neither.
latest=$(sudo docker image inspect -f '{{.Id}}' hostbox-template-base:latest 2>/dev/null || true)
v=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
sed -i "0,/^version = .*/s//version = \"$(echo "$v" | awk -F. '{ $NF = $NF + 1 } 1' OFS=.)\"/" pyproject.toml
echo 'LABEL hostbox.upgrade=1' >>templates/base/Dockerfile
for release in now next; do
    cd ~/"$1"/$release
    sudo env PATH="$PATH" HOME=/root scripts/release.sh >release.log 2>&1 || { tail -n 20 release.log; exit 1; }
    echo "built $(ls out/release/hostbox-*-linux-*.tar.gz)"
    # The build left its base in this engine, where a real host has only what its tarball loads.
    base=$(tar -xzOf out/release/hostbox-*-linux-*.tar.gz --wildcards '*/manifest.json' |
        python3 -c 'import json,sys; print(json.load(sys.stdin)["templates"]["base"]["version"])')
    id=$(sudo docker image inspect -f '{{.Id}}' "$base")
    sudo grep -qx "$id" /var/tmp/busy-server/images || sudo docker image rm -f "$id" >/dev/null
done
if [ -n "$latest" ]; then sudo docker tag "$latest" hostbox-template-base:latest; else
    sudo docker image rm hostbox-template-base:latest >/dev/null 2>&1 || true; fi
EOF

phase doctor
in_vm "sudo now/.venv/bin/hostbox doctor" >"$out/doctor.txt" 2>&1 || failed "doctor says the host is not ready"
cat "$out/doctor.txt"
phase install
began=$(now)
in_vm "sudo sh now/out/release/install.sh --from now/out/release/hostbox-*-linux-*.tar.gz --yes --pool-gib $pool" \
    >"$out/install.txt" 2>&1 || failed "install"
cat "$out/install.txt"
say "install took $(awk "BEGIN { print $(now) - $began }") s"
[ "$status" = 0 ] || exit 1

phase journey
[ "$control" != port-down ] || limactl shell "$vm" sudo sh -c \
    'docker stop panel-proxy >/dev/null && sleep 3 && docker start panel-proxy >/dev/null'
journey --keep keep-1 || failed "journey --keep"
neighbours
phase prune
in_vm "sudo hostbox stop keep-1 >/dev/null && sudo docker image prune -af" >"$out/prune.txt" 2>&1 ||
    failed "stopping keep-1 and the panel's prune"
cat "$out/prune.txt"
journey --check keep-1 || failed "keep-1 starts after the prune"
phase reboot
reboot
in_vm "for _ in \$(seq 120); do curl -sf http://127.0.0.1:8817/healthz >/dev/null && exit 0; sleep 1; done; exit 1" ||
    failed "hostboxd did not answer within 120 s of the boot"
neighbours
journey --check keep-1 || failed "keep-1 after the reboot"
phase again
in_vm "sudo hostbox stop keep-1 >/dev/null" || failed "stopping keep-1"
journey || failed "the journey after the reboot"
journey --check keep-1 || failed "keep-1 before the upgrade"
phase upgrade
upgrade="sudo hostbox host upgrade --from \$next --sha256 \$(sha256sum \$next | cut -d' ' -f1)"
[ "$control" != upgrade-fails ] || upgrade="exit 37"
in_vm "next=\$(echo next/out/release/hostbox-*-linux-*.tar.gz) && $upgrade" >"$out/upgrade.txt" 2>&1
upgraded=$?
cat "$out/upgrade.txt"
[ "$upgraded" = 0 ] || failed "the upgrade exited $upgraded"
new=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml | awk -F. '{ $NF = $NF + 1 } 1' OFS=.)
in_vm "sudo hostbox host status" >"$out/status.txt" 2>&1
cat "$out/status.txt"
grep -q "^hostbox $new, " "$out/status.txt" || failed "the installed version is not $new after the upgrade"
journey --check keep-1 || failed "keep-1 after the upgrade"
neighbours
phase purge
in_vm "sudo hostbox host uninstall --purge --confirm \$(hostname)" || failed "purge"
[ "$control" != purge-leaves ] || limactl shell "$vm" sudo touch "$left"
scripts/lima/busy-server.sh "$vm" snapshot >"$out/B" || failed "snapshot B"
judge_diff
neighbours
