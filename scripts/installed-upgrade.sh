#!/bin/bash
# An upgrade of a real install with machines on it, on a Linux host, with KVM for the
# Firecracker runtime, or on Docker with HOSTBOX_UPGRADE_RUNTIME=docker.
# Run each step from a checkout, the release under test, as a user with passwordless
# sudo, with the release to upgrade from unpacked at OLD (default ../old).
#   build: builds both releases, with HOSTBOX_KERNEL and HOSTBOX_AGENT on Firecracker,
#     and OLD's with HOSTBOX_OLD_AGENT where it is set,
#     the one here with its patch version one past OLD's, in a scratch copy, so that it
#     is an upgrade. On Docker its base gets one more label, so the upgrade brings a new
#     base. The template images the builds leave in the engine go, as a host has none.
#   upgrade: installs OLD, makes a running, a stopped, and a suspended machine and a
#     snapshot, upgrades, and checks each of them, a new machine, and the journal. On
#     Docker the third machine stays running if the runtime refuses to suspend it. On
#     Firecracker a rootfs that nothing names, as one two upgrades old is, must go, and
#     the old release's, which held and its snapshot name and a rollback needs, stay.
#   rollback: the same setup, upgrades, makes a machine, and rolls back.
#   killed finish|rollback: the same setup, then the upgrade killed with SIGKILL, its
#     whole session as a dropped SSH session ends it, at named points, and after each
#     what hostboxd, status, doctor, run's file and held say; then the upgrade again
#     finishes it, or a rollback returns to OLD. finish kills at stopped, starting and
#     started in turn; rollback rolls back after stopped, which runs OLD's own rollback,
#     with no --yes and nothing on stdin, then kills at starting and rolls back, so
#     OLD must be a release that rolls back an upgrade killed before its backup, or
#     one from before that, which must refuse it with "no backup at" and change nothing.
#   purge: removes hostbox with --purge, and the engine and the dirty limits must be as
#     build found them.
# A check that fails prints FAIL and the step exits 1 after the rest have run.
set -u

old=${OLD:-../old}
state=$old/../state
before=$old/../engine.before
runtime=${HOSTBOX_UPGRADE_RUNTIME:-firecracker}
fails=0
vms=0
fail() {
    echo "installed-upgrade: $1" >&2
    exit 1
}
check() {
    if [ "$2" = ok ]; then echo "PASS $1"; else echo "FAIL $1: $2"; fails=$((fails + 1)); fi
}
# Nested KVM can stop after some number of boots: each command that can boot a microVM
# counts first, and the one that would pass MAX_BOOTS does not run. A first install
# boots its test microVM and the self-test's machine, as a rerun on Firecracker does,
# an upgrade the self-test's machine, and a rollback none.
boots() {
    vms=$((vms + $1))
    [ "$runtime" = docker ] && return 0
    echo "microVM boots in this pass: $vms, with $2" >&2
    [ "$vms" -le "${MAX_BOOTS:-1000}" ] || fail "stopped before $2, which would make $vms boots, over MAX_BOOTS"
}
hb() {
    case "$1" in create | start | resume | fork) boots 1 "hostbox $1" ;; esac
    sudo hostbox "$@"
}
in_guest() { hb exec "$1" "$2" 2>&1; }
field() { hb get "$1" --json | python3 -c "import json,sys; print(json.load(sys.stdin)$2)"; }
version_of() { sed -n 's/^version = "\(.*\)"/\1/p' "$1/pyproject.toml"; }
tarball() { echo "$1"/out/release/hostbox-"$(version_of "$1")"-linux-*.tar.gz; }
base_of() {
    # shellcheck disable=SC2046
    tar -xzOf $(tarball "$1") --wildcards '*/manifest.json' |
        python3 -c "import json,sys; print(json.load(sys.stdin)['templates']['base']['version'])"
}
rootfs_of() {
    # shellcheck disable=SC2046
    tar -xzOf $(tarball "$1") --wildcards '*/manifest.json' |
        python3 -c "import json,sys; print(json.load(sys.stdin)['vm']['rootfs']['sha256'])"
}
# The base a release gives a new machine: on Firecracker a root's version is its sha256.
newest() { if [ "$runtime" = docker ]; then base_of "$1"; else rootfs_of "$1" | cut -c1-12; fi; }
# On Firecracker, what a machine booted: its kernel and agent, beside each file it could
# have got, the newest by mtime first, as the runtime picks.
booted() {
    [ "$runtime" = firecracker ] || return 0
    echo "$1 runs $(in_guest "$1" 'uname -r; sha256sum /usr/local/bin/hostbox-agent' | cut -c1-12 | paste -sd' ' -)"
    sudo ls -lt --time-style=+%T.%N /var/lib/hostbox/templates | grep -E ' (base|vmlinux)-'
}
# What a purge must leave as it found it: the engine's objects and the dirty limits.
images() { sudo docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}' | sort; }
# Whether this run may remove a container or an image: never one whose id, or a tag whose
# name, build listed, but a tag this run put on such an image while it keeps another.
ours() {
    local is
    is=$(sudo docker "$1" inspect -f '{{.Id}}' "$2" 2>/dev/null) || return 1
    is=${is#sha256:}
    if [ "$1" = container ]; then ! grep -q "^$is " "$before"; return; fi
    case "$2" in *:*) ! grep -q "^$2 " "$before.images" || return 1 ;; esac
    grep -qx "${is:0:12}" "$before.ids" || return 0
    case "$2" in *:*) [ "$(sudo docker image inspect -f '{{len .RepoTags}}' "$2")" -gt 1 ] ;; *) false ;; esac
}
# Every removal in the cleanup: an image goes with --no-prune, so its parents stay.
drop() {
    sudo docker "$1" inspect "$2" >/dev/null 2>&1 || return 0
    ours "$1" "$2" || { echo "kept $1 $2: it was on the engine when build listed it" >&2 && return 1; }
    if [ "$1" = image ]; then sudo docker image rm --no-prune "$2"; else sudo docker container rm "$2"; fi
}
# After the builds: each tag the engine held goes back on the image it named, as an old
# release's build moves its export tools' latest, before anything goes. Then each tag
# the builds added, and the images they left untagged, each child first.
tidy() {
    local tag was
    while read -r tag was; do
        case "$tag" in *'<none>'*) continue ;; esac
        [ "$(sudo docker image inspect -f '{{.Id}}' "$tag" 2>/dev/null | cut -c8-19)" = "$was" ] ||
            sudo docker tag "$was" "$tag"
    done <"$before.images"
    images | comm -13 "$before.images" - | while read -r tag _; do
        case "$tag" in *'<none>'*) ;; *) drop image "$tag" >/dev/null ;; esac
    done
    local left=-1 now  # a parent goes only after its child: again while one more went
    while now=$(sudo docker images -aq | sort -u | comm -13 "$before.ids" - | wc -l) &&
        [ "$now" -gt 0 ] && [ "$now" != "$left" ]; do
        left=$now
        sudo docker images -aq | sort -u | comm -13 "$before.ids" - |
            while read -r id; do drop image "$id" >/dev/null 2>&1; done
    done
}
engine() {
    images
    sudo docker images -aq | sort -u
    sudo docker ps -a --no-trunc --format '{{.ID}} {{.Names}} {{.Image}} {{.State}}' | sort
    sudo docker volume ls -q | sort
    sudo docker network ls --format '{{.ID}} {{.Name}}' | sort
    sysctl vm.dirty_bytes vm.dirty_background_bytes vm.dirty_ratio vm.dirty_background_ratio
}
api() { curl -s -H "Authorization: Bearer $(sudo cat /etc/hostbox/token)" "http://127.0.0.1:8817$1"; }
holders() { sudo docker ps -a --filter label=hostbox.hold --format '{{.Names}} {{.Label "hostbox.install"}}' | sort; }
dirty() { sysctl -n vm.dirty_bytes vm.dirty_background_bytes vm.dirty_ratio vm.dirty_background_ratio | paste -sd' ' -; }
# The microVMs running, each a firecracker process: the same pid and start is the same boot.
vmms() { ps -C firecracker -o pid=,lstart= | sort; }
container() { sudo docker inspect -f '{{.Id}} {{.State.StartedAt}}' "hostbox-$(field "$1" "['id']")"; }
# What the engine and this install's records hold at a point, under $state/seen.*: every
# image id, hostbox's template images with each tag, the holders, and the two records.
seen() {
    {
        sudo docker images -aq --no-trunc | sort -u
        sudo docker images -a --no-trunc --filter label=hostbox.template \
            --format '{{.ID}} {{.Repository}}:{{.Tag}} {{.CreatedAt}}' | sort
        sudo docker ps -a --filter label=hostbox.hold \
            --format '{{.Names}} {{.Image}} {{.State}} install={{.Label "hostbox.install"}}' | sort
        for record in images built; do
            echo "$record.json: $(sudo cat /var/lib/hostbox/$record.json 2>/dev/null || echo none)"
        done
    } >"$state/seen.$(echo "$1" | tr -c 'a-z0-9.\n' -)"
}
# Which image dev's latest names, beside the dev each release built.
devs() {
    seen "$1"
    at=$(sudo docker image inspect -f '{{.Id}}' hostbox-template-dev:latest 2>/dev/null | cut -c8-19)
    echo "dev after $1: latest ${at:-none}, $(version_of "$old")'s $(cat "$state/dev.old" 2>/dev/null || echo none)," \
        "$(version_of .)'s $(cat "$state/dev.new.id" 2>/dev/null || echo none);" \
        "tags $(sudo docker images --format '{{.Tag}}={{.ID}}' hostbox-template-dev | sort | paste -sd' ' -)"
}
build() {
    sudo rm -rf "$1/out/release"
    mkdir -p "$1/out"
    vm=()
    if [ "$runtime" != docker ]; then
        agent=${HOSTBOX_AGENT:?a Firecracker release needs HOSTBOX_AGENT}
        [ "$1" != "$old" ] || agent=${HOSTBOX_OLD_AGENT:-$agent}
        vm=(HOSTBOX_KERNEL="${HOSTBOX_KERNEL:?a Firecracker release needs HOSTBOX_KERNEL}" HOSTBOX_AGENT="$agent")
    fi
    # shellcheck disable=SC2024
    (cd "$1" && sudo env PATH="$PATH" HOME=/root HOSTBOX_OLD_SNAPSHOT=1 HOSTBOX_RELEASE_TREE=1 ${vm[@]+"${vm[@]}"} scripts/release.sh >out/release.log 2>&1) ||
        fail "the release in $1 failed: $(tail -n 5 "$1/out/release.log")"
}
unit() {
    systemctl cat hostboxd >"$state/unit.$1"
    score=$(systemd-analyze security hostboxd 2>/dev/null | tail -n 1)
    pid=$(systemctl show -p MainPID --value hostboxd)
    echo "unit $1: $(grep -c '' "$state/unit.$1") lines, $score, hostboxd $(grep CapBnd "/proc/$pid/status")"
    reload=$(systemctl show -p NeedDaemonReload --value hostboxd)
    check "systemd runs hostboxd from the unit on disk, $1" "$([ "$reload" = no ] && echo ok ||
        echo "NeedDaemonReload=$reload")"
}

install() {
    [ ! -e /var/lib/hostbox ] || fail "/var/lib/hostbox exists: start from a host without hostbox"
    rm -rf "$state" && mkdir -p "$state"
    touch "$state/ours" # the host held no hostbox, so whatever is there from here on is this run's
    boots 2 "the install's test microVM and self-test"
    sudo sh "$old/out/release/install.sh" --from "$(tarball "$old")" --runtime "$runtime" \
        ${POOL_GIB:+--pool-gib "$POOL_GIB"} >"$state/install.log" 2>&1 ||
        fail "the install of $(version_of "$old") failed: $(tail -n 5 "$state/install.log")"
    echo "installed $(version_of "$old"): $(hb host status | head -n 1)"
    sudo cat /etc/hostbox/install_id >"$state/install_id"
    hb host status | grep -q "runtime $runtime" || fail "$old installed without \
$runtime, and this is the $runtime upgrade: on Firecracker its release must carry Firecracker"
    dirty >"$state/dirty.old"
    echo "$(version_of "$old") left the dirty limits at $(cat "$state/dirty.old") (bytes, background bytes, ratio, background ratio)"
    unit before
}

setup() {
    echo "value-$$" | hb secrets set KEY --host pypi.org >/dev/null || fail "no secret"
    hb create --name run --disk-gib 2 --egress allowlist --allow pypi.org --secret KEY >/dev/null ||
        fail "run did not start"
    in_guest run 'echo kept > /data/home/kept; cat /proc/sys/kernel/random/boot_id' \
        >"$state/run.boot"
    [ "$runtime" = firecracker ] || container run >"$state/run.boot"
    hb jobs start run 'echo $$ > /data/home/pid; exec sleep 100000' >/dev/null
    sleep 2
    in_guest run 'cut -d" " -f22 /proc/$(cat /data/home/pid)/stat' >"$state/run.began"
    hb create --name held --disk-gib 2 >/dev/null || fail "held did not start"
    in_guest held 'echo kept > /data/home/kept' >/dev/null
    hb stop held >/dev/null || fail "held did not stop"
    hb snapshot save held --name held-saved >/dev/null || fail "no snapshot of held"
    hb create --name nap --disk-gib 2 >/dev/null || fail "nap did not start"
    hb jobs start nap 'i=0; while :; do i=$((i+1)); echo $i > /data/home/count; sleep 1; done' \
        >/dev/null
    sleep 3
    if hb suspend nap >/dev/null 2>"$state/said"; then
        touch "$state/nap.suspended"
    else
        [ "$runtime" = docker ] || fail "nap did not suspend: $(cat "$state/said")"
        check "Docker refuses to suspend nap, as its capabilities say" \
            "$(grep -q 'cannot suspend' "$state/said" && echo ok || cat "$state/said")"
    fi
    echo "made run, held, held-saved, and nap: $(hb ls | tail -n +2 | wc -l) machines"
}

# A dev that OLD built, a machine on it, and OLD's holders, which name no install.
older() {
    sudo hostbox template build dev --dockerfile "$old/templates/dev/Dockerfile" >"$state/dev.log" 2>&1 ||
        fail "$(version_of "$old") did not build dev: $(tail -n 3 "$state/dev.log")"
    hb create --name devm --template dev --disk-gib 3 >/dev/null || fail "devm did not start"
    in_guest devm 'echo kept > /data/home/kept' >/dev/null
    field devm "['template']['version']" >"$state/dev.old"
    devs "$(version_of "$old")'s build of dev"
    sleep 20 # a pass of OLD's hostboxd holds the new version
    holders | awk '$2 == "" && $1 ~ /^hostbox-hold-/ { print $1 }' >"$state/holders.old"
    echo "$(version_of "$old") built dev $(field devm "['template']['version']") and holds \
$(grep -c '' "$state/holders.old") versions with holders that name no install"
}

templates=/var/lib/hostbox/templates
plant() {
    head -c 64M /dev/urandom >"$state/stray"
    stray=base-$(sha256sum "$state/stray" | cut -d' ' -f1).ext4
    sudo cp "$state/stray" "$templates/$stray"
    sudo touch -d @0 "$templates/$stray" # the oldest, so no create picks it
    rm "$state/stray"
    echo "$stray" >"$state/stray.name"
}
pruned() {
    stray=$(cat "$state/stray.name")
    check "the upgrade removed $stray, which nothing names" \
        "$(sudo test -e "$templates/$stray" && echo kept || echo ok)"
    check "the upgrade said it removed base ${stray:5:12} and the 64 MiB it gave back" \
        "$(grep -q "base ${stray:5:12} (64 MiB)" "$state/upgrade.log" && echo ok ||
            grep Removed "$state/upgrade.log" || echo silent)"
    kept=base-$(rootfs_of "$old").ext4
    check "$kept, which held, its snapshot, and a rollback name, is kept" \
        "$(sudo test -e "$templates/$kept" && echo ok || echo gone)"
}

reach() {
    in_guest "$1" 'curl -sS -o /dev/null -w %{http_code} -H "Authorization: $KEY" https://pypi.org/simple/'
}
substituted() {
    id=$(field "$1" "['id']")
    curl -s -H "Authorization: Bearer $(sudo cat /etc/hostbox/token)" \
        http://127.0.0.1:8817/metrics |
        sed -n "s/^hostbox_egress_requests_total{.*\"$id\".*substituted.*} //p" | cut -d. -f1
}

upgrade_to() {
    next=$(tarball .)
    since=$(date '+%Y-%m-%d %H:%M:%S')
    echo "$since" >"$state/since"
    boots 1 "the upgrade's self-test" # before the samplers start, so a stop here leaves none
    (while :; do
        code=$(curl -s -m 1 -o /dev/null -w '%{http_code}' http://127.0.0.1:8817/healthz)
        echo "$(date +%s.%N) $code"
        sleep 0.2
    done) >"$state/healthz" &
    poll=$!
    (while :; do dirty; sleep 0.2; done) >"$state/dirty" &
    sampler=$!
    sum=$(sha256sum "$next" | cut -d' ' -f1)
    sudo hostbox host upgrade --from "$next" --sha256 "$sum" >"$state/upgrade.log" 2>&1
    done=$?
    sleep 2
    kill "$poll" "$sampler"
    cat "$state/upgrade.log"
    gap=$(awk '$2 != 200 { if (!s) s = $1 } $2 == 200 && s { g = $1 - s; if (g > m) m = g; s = 0 }
        END { if (s) m = -1; printf "%.1f", m }' "$state/healthz")
    echo "healthz did not answer for $gap s"
    check "the upgrade exits 0" "$([ "$done" = 0 ] && echo ok || echo "exit $done")"
    moved=$(sort -u "$state/dirty" | grep -vxF "$(cat "$state/dirty.old")" | paste -sd';' -)
    check "the dirty limits stayed $(cat "$state/dirty.old") in all $(grep -c '' "$state/dirty") samples, 0.2 s apart" \
        "${moved:-ok}"
    unit after
}

journal() {
    sleep 20
    sudo journalctl -u hostboxd --since "$(cat "$state/since")" -o cat >"$state/journal"
    grep WARNING "$state/journal" | sed 's/i_[0-9a-z]*:/i_*:/' | sort | uniq -c
    found=$(grep -i 'traceback\|namespace' "$state/journal" | head -n 5)
    check "the journal has no traceback and no namespace error" "${found:-ok}"
}

checks() {
    want=$(version_of .)
    boot=$(in_guest run 'cat /proc/sys/kernel/random/boot_id')
    [ "$runtime" = firecracker ] || boot=$(container run)
    check "run kept its $([ "$runtime" = docker ] && echo container || echo boot id)" "$([ "$boot" = "$(cat "$state/run.boot")" ] && echo ok ||
        echo "$(cat "$state/run.boot") became $boot")"
    began=$(in_guest run 'cut -d" " -f22 /proc/$(cat /data/home/pid)/stat 2>&1')
    check "a process run started before the upgrade is still there" \
        "$([ "$began" = "$(cat "$state/run.began")" ] && echo ok || echo "found $began")"
    age=$(in_guest run 'echo $(($(date +%s) - $(stat -c %Y /run/hostbox/lease)))')
    check "run's lease was renewed in the last minute" \
        "$([ "$age" -le 60 ] 2>/dev/null && echo ok || echo "$age")"
    check "run's exec works and has its file" \
        "$(out=$(in_guest run 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
    count=$(substituted run)
    code=$(reach run)
    check "run reaches pypi.org" "$([ "$code" = 200 ] && echo ok || echo "got $code")"
    after=$(substituted run)
    check "the proxy still substitutes run's secret" \
        "$([ "${after:-0}" -gt "${count:-0}" ] && echo ok || echo "count ${count:-none} to ${after:-none}")"
    hb fork held --name forked >/dev/null 2>"$state/said"
    check "a fork of the stopped held has its file" \
        "$(out=$(in_guest forked 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$(cat "$state/said") $out")"
    deletes forked
    hb start held >/dev/null 2>"$state/said"
    check "held starts and has its file" \
        "$(out=$(in_guest held 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$(cat "$state/said") $out")"
    : >"$state/said"
    [ ! -e "$state/nap.suspended" ] || hb resume nap >/dev/null 2>"$state/said"
    first=$(in_guest nap 'cat /data/home/count')
    sleep 3
    then=$(in_guest nap 'cat /data/home/count')
    check "nap is running with its counter going" \
        "$([ "${then:-0}" -gt "${first:-0}" ] 2>/dev/null && echo ok || echo "$(cat "$state/said") $first then $then")"
    hb create --name copy --snapshot held-saved >/dev/null 2>"$state/said"
    check "a disk made from the snapshot has the file" \
        "$(out=$(in_guest copy 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$(cat "$state/said")")"
    hb create --name fresh --disk-gib 2 >/dev/null 2>"$state/said"
    out=$(in_guest fresh 'echo new')
    if [ "$runtime" = docker ]; then
        check "held's base $(base_of "$old") is still on the host" \
            "$(sudo docker image inspect "$(base_of "$old")" >/dev/null 2>&1 && echo ok || echo gone)"
        got=$(field fresh "['template']['version']")
        check "a new machine gets the new base $(base_of .)" "$([ "$got" = "$(base_of .)" ] && echo ok || echo "$got")"
    fi
    timeout 60 sudo hostbox rm --yes fresh >/dev/null 2>>"$state/said" && removed=yes || removed=no
    check "a new machine creates, execs, and deletes" \
        "$([ "$out" = new ] && [ "$removed" = yes ] && gone fresh && echo ok || echo "$(cat "$state/said") $out")"
    check "host status names $want" "$(hb host status | grep -q "$want" && echo ok ||
        hb host status | head -n 1)"
    hb doctor >"$state/doctor" 2>&1
    code=$?
    grep '^warn\|^fail' "$state/doctor"
    check "doctor exits 0" "$([ "$code" = 0 ] && echo ok || echo "exit $code")"
    newest=$(newest .)
    check "template ls names the new base $newest" "$(hb template ls | grep -q "$newest" && echo ok || echo no)"
    hb token create upgraded >"$state/token" 2>&1
    token=$(grep -o 'hba_[A-Za-z0-9_-]*' "$state/token" | head -n 1)
    url=http://127.0.0.1:8817/v1/machines
    before=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" $url)
    hb token revoke upgraded >/dev/null 2>&1
    after=$(curl -s -o /dev/null -w '%{http_code}' -H "Authorization: Bearer $token" $url)
    check "a token made after the upgrade works, and not once revoked" \
        "$([ "$before $after" = "200 401" ] && echo ok || echo "$before then $after")"
    slice_limits
    deletes copy
}

# The slice's limits against the config, on both runtimes, as the unit gives them and as
# the kernel enforces them on the running slice.
cgroup=/sys/fs/cgroup/hostbox.slice
config=/etc/hostbox/config.toml
slice_limits() {
    budget=$(sudo sed -n 's/^mem_budget_mib = //p' "$config")
    max=$(systemctl show -p MemoryMax --value hostbox.slice)
    enforced=$(cat "$cgroup/memory.max")
    # shellcheck disable=SC2017 # the installer rounds the MiB down, as here
    check "the slice enforces MemoryMax 110 percent of the config's $budget MiB" \
        "$([ "$max" = $((budget * 11 / 10 * 1048576)) ] && [ "$enforced" = "$max" ] && echo ok ||
            echo "unit $max, kernel $enforced")"
    vcpus=$(sudo sed -n 's/^vcpu_budget = //p' "$config")
    want="0-$(( (vcpus / 8 > 1 ? vcpus / 8 : 1) - 1 ))"
    unit=$(systemctl cat hostbox.slice | sed -n 's/^AllowedCPUs=//p')
    shown=$(systemctl show -p AllowedCPUs --value hostbox.slice)
    kernel=$(cat "$cgroup/cpuset.cpus" 2>/dev/null)
    [ "$(cpu_set "$kernel")" != none ] || kernel="that cannot be read"
    check "the slice enforces the config's CPUs $want" "$(
        for got in "$unit" "$shown" "$kernel"; do
            [ "$(cpu_set "$got")" = "$(cpu_set "$want")" ] ||
                { echo "unit $unit, systemd $shown, kernel $kernel"; exit; }
        done
        echo ok)"
}

# The CPUs a kernel list such as 0-1,4 names, in order, or none where it is not one,
# by the rule of doctor's Slice row: hostbox/host/recall.py's cpu_set on cpuset.cpus.
cpu_set() {
    python3 -c 'import re, sys
one = r"([0-9]{1,4})(?:-([0-9]{1,4}))?"
parts = [re.fullmatch(one, p) for p in sys.argv[1].strip().split(",")]
bad = not all(parts) or any(int(m[2] or m[1]) < int(m[1]) for m in parts)
cpus = {c for m in parts if not bad for c in range(int(m[1]), int(m[2] or m[1]) + 1)}
print("none" if bad else ",".join(map(str, sorted(cpus))))' "$1"
}

# What is new since OLD, on Docker: holders, the pool, the dirty limits, and dev.
newer() {
    id=$(cat "$state/install_id") old_count=$(grep -c '' "$state/holders.old")
    now=$(holders)
    lost=$(echo "$now" | awk '$2 == "" { print $1 }' | comm -13 - "$state/holders.old" | paste -sd' ' -)
    check "$(version_of "$old")'s $old_count holders that name no install are all still there" "${lost:-ok}"
    mine=$(echo "$now" | awk -v id="$id" '$2 == id && index($1, "hostbox-hold-" id "-") == 1' | wc -l)
    check "beside them, $mine holders labelled with this install" "$([ "$mine" -gt 0 ] && echo ok || echo none)"
    # OLD's hostboxd runs on while the upgrade loads the new base, and may hold it too.
    older=$(echo "$now" | awk '$2 == "" && $1 ~ /^hostbox-hold-/ { print $1 }')
    since=$(echo "$older" | comm -13 "$state/holders.old" - | paste -sd' ' -)
    [ -z "$since" ] || echo "holders that name no install, made since $(version_of "$old") was listed: $since"
    count=$(api /v1/pool | python3 -c "import json,sys; print(json.load(sys.stdin)['olderHolders']['count'])")
    check "GET /v1/pool olderHolders.count is $(echo "$older" | grep -c .)" \
        "$([ "$count" = "$(echo "$older" | grep -c .)" ] && echo ok || echo "$count")"
    check "doctor has the Older holders note" "$(grep '^note *Older holders' "$state/doctor" >/dev/null && echo ok || echo silent)"
    lost=$({
        api /v1/machines | python3 -c "import json,sys; [print(m['template']['version']) for m in json.load(sys.stdin)['machines']]"
        api /v1/snapshots | python3 -c "import json,sys; [print(s['template']['version']) for s in json.load(sys.stdin)['snapshots']]"
    } | sort -u | while read -r v; do sudo docker image inspect "$v" >/dev/null 2>&1 || echo "$v"; done)
    check "every version a machine or a snapshot names has its image" "${lost:-ok}"
    check "the snapshot $(version_of "$old") made is listed" "$(hb snapshot ls | grep -qw held-saved && echo ok || echo no)"
    for _ in $(seq 12); do
        out=$(api /v1/pool | python3 -c "import json,sys; o = json.load(sys.stdin).get('outsidePool') or {}
print('ok' if not o.get('snapshots') else json.dumps(o) if o.get('failed') else '')")
        [ -z "$out" ] || break
        sleep 5
    done
    check "GET /v1/pool has no snapshot outside the pool, or says why" "${out:-still outside after a minute}"
    if [ "$(cut -d' ' -f1,2 "$state/dirty.old")" = "67108864 16777216" ]; then
        check "the upgrade keeps the dirty limits" "$([ "$(dirty)" = "$(cat "$state/dirty.old")" ] && echo ok || dirty)"
        check "the config records no writes_held" "$(sudo grep '^writes_held' /etc/hostbox/config.toml || echo ok)"
        check "the upgrade names --measure-dirty-limits" \
            "$(grep -q -- --measure-dirty-limits "$state/upgrade.log" && echo ok || echo silent)"
        check "doctor names --measure-dirty-limits, as the upgrade does" \
            "$(grep -q -- --measure-dirty-limits "$state/doctor" && echo ok || echo silent)"
    else
        echo "$(version_of "$old") left the host's own dirty limits, so the upgrade has none to keep"
    fi
    was=$(field devm "['template']['version']")
    (cd /tmp && sudo hostbox template build dev) >"$state/dev.new" 2>&1
    code=$?
    tail -n 3 "$state/dev.new"
    made=$(grep -o 'sha256:[0-9a-f]\{12\}' "$state/dev.new" | tail -n 1 | cut -c8-)
    echo "$made" >"$state/dev.new.id"
    devs "$(version_of .)'s build of dev"
    check "the new release builds dev from its own sources" "$([ "$code" = 0 ] && echo ok || echo "exit $code")"
    check "the build keeps devm's dev $was and says why" \
        "$(grep -q "Kept template dev $was" "$state/dev.new" && echo ok || echo silent)"
    hb template ls >"$state/ls" 2>&1
    check "template ls lists dev $was and ${made:-none}" \
        "$(grep -q "$was" "$state/ls" && grep -q "${made:-none}" "$state/ls" && echo ok || cat "$state/ls")"
    hb admin gc --templates --yes >"$state/gc" 2>&1
    code=$?
    check "admin gc --templates --yes exits 0 and keeps dev $was" "$([ "$code" = 0 ] &&
        sudo docker image inspect "$was" >/dev/null 2>&1 && echo ok || echo "exit $code: $(tail -n 2 "$state/gc")")"
    check "devm has its file" "$(out=$(in_guest devm 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
    hb create --name devnew --template dev --disk-gib 3 >/dev/null 2>"$state/said"
    got=$(field devnew "['template']['version']" 2>&1)
    check "a new machine on dev gets ${made:-none}" "$([ "$got" = "$made" ] && echo ok || echo "$got $(cat "$state/said")")"
    deletes devnew
}

# A rerun that measures whether the kernel needs the dirty limits, and acts on it.
measured() {
    next=$(tarball .)
    boots 2 "the rerun's test microVM and self-test"
    sudo hostbox host install --from "$next" --sha256 "$(sha256sum "$next" | cut -d' ' -f1)" \
        --measure-dirty-limits --yes >"$state/measure.log" 2>&1
    code=$?
    cat "$state/measure.log"
    check "the rerun with --measure-dirty-limits exits 0" "$([ "$code" = 0 ] && echo ok || echo "exit $code")"
    case "$(sudo sed -n 's/^writes_held = //p' /etc/hostbox/config.toml)" in
    true)
        # Where the file records nothing they replaced, the run sets the kernel's defaults.
        check "the run leaves no command to run" "$(grep -E 'puts back now|next boot' "$state/measure.log" || echo ok)"
        check "the run says what it put back" \
            "$(grep -qE "Put vm.dirty|Set the kernel's defaults|leaves the dirty limits as they are" "$state/measure.log" && echo ok || echo silent)"
        check "the write held, so the pair is gone: $(dirty)" "$(dirty | grep -q '^0 0 ' && echo ok || dirty)"
        check "the file sets no dirty limit" \
            "$(sudo grep '^vm\.dirty' /etc/sysctl.d/90-hostbox.conf | paste -sd' ' - | sed 's/^$/ok/')"
        ;;
    false) check "the writer was killed, so the pair stays" \
        "$([ "$(dirty)" = "$(cat "$state/dirty.old")" ] && echo ok || dirty)" ;;
    *) check "the config records writes_held" "none" ;;
    esac
    hb doctor 2>&1 | grep -A1 'Dirty limits'
    check "no hostbox-dirty unit is left" "$(systemctl list-units --all --no-legend 'hostbox-dirty*' | grep . || echo ok)"
    check "run's exec works after the rerun" \
        "$(out=$(in_guest run 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
}

# Gone only when the listing itself answered and does not name it.
gone() {
    listed=$(hb ls) || return 1
    ! echo "$listed" | grep -qw "$1"
}

deletes() {
    for name in "$@"; do
        begun=$(date +%s)
        timeout 60 sudo hostbox rm --yes "$name" >/dev/null 2>"$state/said" && removed=yes || removed=no
        took=$(($(date +%s) - begun))
        check "$name deletes within a minute" "$([ "$removed" = yes ] && gone "$name" &&
            [ "$took" -le 60 ] && echo ok || echo "$took s $(cat "$state/said")")"
    done
}

rolled() {
    hb create --name later --disk-gib 2 >/dev/null 2>&1 || check "later starts on the upgrade" "no"
    later=$(field later "['id']")
    sudo hostbox host upgrade --rollback --yes >"$state/rollback.log" 2>&1
    done=$?
    cat "$state/rollback.log"
    check "the rollback exits 0" "$([ "$done" = 0 ] && echo ok || echo "exit $done")"
    check "the rollback named later and its disk" "$(grep -c "later ($later)" \
        "$state/rollback.log" | grep -qx 2 && echo ok || echo silent)"
    unit rolled
    was=$(version_of "$old")
    check "host status names $was" "$(hb host status | grep -q "$was" && echo ok ||
        hb host status | head -n 1)"
    check "$was answers" "$(curl -sf http://127.0.0.1:8817/healthz >/dev/null && echo ok || echo no)"
    check "run is intact and usable" \
        "$(out=$(in_guest run 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
    hb start held >/dev/null 2>"$state/said"
    check "held starts and has its file" \
        "$(out=$(in_guest held 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$(cat "$state/said") $out")"
    check "later is unknown to the database" "$(gone later && echo ok || echo listed)"
    check "later's disk is reported as an orphan" \
        "$(hb admin gc | grep -q "$later" && echo ok || hb admin gc)"
    check "later's disk is still there" "$({ sudo find /var/lib/hostbox -name "$later.ext4"
        [ "$runtime" = firecracker ] || sudo docker volume ls -q --filter "name=$later"; } | grep -q . &&
        echo ok || echo gone)"
    hb create --name back --disk-gib 2 >/dev/null 2>"$state/said"
    got=$(field back "['template']['version']" 2>&1)
    check "a new machine gets $was's base $(newest "$old") back" \
        "$([ "$got" = "$(newest "$old")" ] && echo ok || echo "$got $(cat "$state/said")")"
    booted back
    deletes back
    if [ -e "$state/holders.old" ]; then
        check "devm runs on $was with its file" \
            "$(out=$(in_guest devm 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
        check "the rollback names the dev $(version_of .) built, with its docker rmi" \
            "$(grep "Built by $(version_of .), and kept: template dev" "$state/rollback.log" | grep -q 'docker rmi' &&
                echo ok || echo silent)"
        echo "after the rollback the dirty limits are $(dirty)"
        devs "the rollback"
    fi
    check "the unit after the rollback is the one before" \
        "$(cmp -s "$state/unit.before" "$state/unit.rolled" && echo ok ||
            diff "$state/unit.before" "$state/unit.rolled" | head -n 5)"
    deletes run held nap
    journal
    # The host still holds the new base, so this upgrade loads nothing.
    next=$(tarball .)
    boots 1 "the upgrade's self-test"
    sudo hostbox host upgrade --from "$next" --sha256 "$(sha256sum "$next" | cut -d' ' -f1)" \
        >"$state/again.log" 2>&1 && again=ok || again=$(tail -n 3 "$state/again.log")
    check "the upgrade again after the rollback exits 0" "$again"
    [ ! -e "$state/dev.old" ] || devs "the upgrade again"
    hb create --name again --disk-gib 2 >/dev/null 2>"$state/said"
    got=$(field again "['template']['version']" 2>&1)
    check "after it a new machine gets the new base $(newest .)" \
        "$([ "$got" = "$(newest .)" ] && echo ok || echo "$got $(cat "$state/said")")"
    booted again
    deletes again
    [ "${1:-}" != keep ] || return 0
    # Back once more, so the purge that follows is the old release's own.
    sudo hostbox host upgrade --rollback --yes >"$state/rollback2.log" 2>&1 && again=ok ||
        again=$(tail -n 3 "$state/rollback2.log")
    check "a second rollback exits 0" "$again"
    check "host status names $was" "$(hb host status | grep -q "$was" && echo ok ||
        hb host status | head -n 1)"
}

# A systemctl first on the upgrade's PATH, which kills the upgrade's session at one point:
#   stopped: once hostboxd has stopped, before the backup.
#   starting: before hostboxd starts, the database migrated, the link moved, the files written.
#   started: once the new hostboxd answers, before the upgrade records that it is done.
killed_at() {
    mkdir -p "$state/shim"
    shim=$(cd "$state/shim" && pwd)
    cat >"$shim/systemctl" <<EOF
#!/bin/sh
die() { /bin/kill -9 -- -\$(ps -o pgid= \$\$ | tr -d ' '); }
case "$1 \$*" in
"stopped stop hostboxd") /usr/bin/systemctl "\$@"; die ;;
"starting enable --now hostboxd") die ;;
"started enable --now hostboxd")
    /usr/bin/systemctl "\$@"
    until curl -sf -o /dev/null http://127.0.0.1:8817/healthz; do sleep 0.2; done
    die ;;
esac
exec /usr/bin/systemctl "\$@"
EOF
    chmod +x "$shim/systemctl"
    next=$(tarball .)
    sum=$(sha256sum "$next" | cut -d' ' -f1)
    boots 1 "the upgrade's self-test, though the kill comes before it"
    sudo setsid -w env PATH="$shim:$PATH" hostbox host upgrade --from "$next" --sha256 "$sum" \
        >"$state/killed.$1.log" 2>&1
    done=$?
    tail -n 3 "$state/killed.$1.log"
    check "the upgrade was killed at $1" "$([ "$done" = 137 ] && echo ok || echo "exit $done")"
    echo "== after the kill at $1"
    active=$(systemctl is-active hostboxd)
    echo "systemctl is-active hostboxd: $active"
    hb host status >"$state/status.$1" 2>&1
    code=$?
    cat "$state/status.$1"
    check "host status exits 0" "$([ "$code" = 0 ] && echo ok || echo "exit $code")"
    check "host status says the upgrade did not finish and names both ways on" \
        "$(tr -s ' \n' ' ' <"$state/status.$1" | grep -q 'did not finish. Run the upgrade again to finish, or hostbox host upgrade --rollback' && echo ok || echo silent)"
    hb doctor >"$state/doctor.$1" 2>&1
    code=$?
    grep -i -A1 'upgrade' "$state/doctor.$1"
    check "doctor exits 0, as a warning does" "$([ "$code" = 0 ] && echo ok || echo "exit $code")"
    check "doctor warns that the upgrade did not finish" \
        "$(grep -q 'did not finish' "$state/doctor.$1" && echo ok || echo silent)"
    if [ "$runtime" = docker ]; then
        out=$(sudo docker exec "hostbox-$(cat "$state/run.id")" cat /data/home/kept 2>&1)
        check "run still runs in the engine with its file" "$([ "$out" = kept ] && echo ok || echo "$out")"
    else
        now=$(vmms)
        check "run's microVM is the process it was before the kills" \
            "$([ "$now" = "$(cat "$state/vmm")" ] && echo ok || echo "$(cat "$state/vmm") became ${now:-none}")"
        if [ "$active" = active ]; then
            boot=$(in_guest run 'cat /proc/sys/kernel/random/boot_id; cat /data/home/kept' | paste -sd' ' -)
            check "run kept its boot id and its file" \
                "$([ "$boot" = "$(cat "$state/run.boot") kept" ] && echo ok || echo "$boot")"
        fi
    fi
    if [ "$active" = active ]; then
        hb start held >"$state/said" 2>&1 && hb stop held >>"$state/said" 2>&1
        code=$?
        check "held starts and stops" "$([ "$code" = 0 ] && echo ok || tail -n 2 "$state/said")"
    else
        sudo hostbox start held >"$state/said" 2>&1 # boots nothing, with no hostboxd
        code=$?
        check "held's start says hostboxd is unavailable" "$([ "$code" != 0 ] &&
            grep -q host_unavailable "$state/said" && echo ok || tail -n 2 "$state/said")"
    fi
}

# OLD's rollback after a kill at $1: it asks nothing, and OLD runs as it did.
rolled_back() {
    sudo hostbox host upgrade --rollback "${@:2}" </dev/null >"$state/rollback.$1.log" 2>&1
    done=$?
    cat "$state/rollback.$1.log"
    check "the rollback after $1 exits 0" "$([ "$done" = 0 ] && echo ok || echo "exit $done")"
    check "hostboxd is active" "$(systemctl is-active hostboxd | grep -qx active && echo ok || echo no)"
    was=$(version_of "$old")
    check "host status names $was and nothing unfinished" "$(hb host status | grep -q "^hostbox $was," &&
        ! hb host status | grep -q 'did not finish' && echo ok || hb host status | head -n 3)"
    check "run is intact and usable" \
        "$(out=$(in_guest run 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$out")"
    hb start held >/dev/null 2>"$state/said"
    check "held starts and has its file" \
        "$(out=$(in_guest held 'cat /data/home/kept'); [ "$out" = kept ] && echo ok || echo "$(cat "$state/said") $out")"
    check "held stops" "$(hb stop held 2>&1 >/dev/null && echo ok)"
    hb create --name back --disk-gib 2 >/dev/null 2>"$state/said"
    got=$(field back "['template']['version']" 2>&1)
    want=$(newest "$old")
    check "a new machine gets $was's base $want" \
        "$([ "$got" = "$want" ] && echo ok || echo "$got $(cat "$state/said")")"
    deletes back
}

# OLD from before the record checks only for the backup, so it refuses a rollback after
# a kill before it and changes nothing; the upgrade again, the kill at starting, goes on.
refused() {
    sudo hostbox host upgrade --rollback </dev/null >"$state/rollback.$1.log" 2>&1
    done=$?
    cat "$state/rollback.$1.log"
    check "OLD, from before the record, refuses the rollback after $1 with no backup at" \
        "$([ "$done" = 1 ] && grep -q 'no backup at' "$state/rollback.$1.log" && echo ok || echo "exit $done")"
    check "and changes nothing" "$(hb host status 2>&1 | cmp -s - "$state/status.$1" &&
        ! systemctl -q is-active hostboxd && echo ok || hb host status | head -n 3)"
}

killed() {
    field run "['id']" >"$state/run.id"
    vmms >"$state/vmm"
    date '+%Y-%m-%d %H:%M:%S' >"$state/since"
    if [ "$1" = finish ]; then
        for point in stopped starting started; do killed_at "$point"; done
        upgrade_to
        checks
        deletes run held nap
        journal
        return
    fi
    killed_at stopped
    if grep -q '^    if not backup.exists():' "$old/hostbox/host/install.py"; then
        refused stopped
    else
        rolled_back stopped
    fi
    killed_at starting
    rolled_back starting --yes
    deletes run held nap
    journal
}

case "${1:-}" in
build)
    from=$(version_of "$old")
    next=$(echo "$from" | awk -F. '{ $NF = $NF + 1 } 1' OFS=.)
    sed -i "0,/^version = \".*\"/s//version = \"$next\"/" pyproject.toml
    [ "$runtime" = firecracker ] || echo 'LABEL hostbox.upgrade=1' >>templates/base/Dockerfile
    [ -e /var/lib/hostbox ] || { engine >"$before" && images >"$before.images" &&
        sudo docker images -aq | sort -u >"$before.ids"; }
    build "$old" && build .
    echo "built $from from $old and $next here"
    if [ "$runtime" = docker ]; then
        [ "$(base_of "$old")" != "$(base_of .)" ] || fail "both releases carry base $(base_of .)"
        echo "base $(base_of "$old") in $from, $(base_of .) in $next"
    fi
    # A release built before builds removed what they made leaves its base in this
    # engine, where a real host has only what its tarball loads.
    tidy
    engine | diff "$before" - || fail "the builds left the engine changed"
    ;;
killed)
    install
    setup
    killed "${2:-finish}"
    echo "$fails checks failed; this pass counted $vms boots on $runtime, the installer's included"
    [ "$fails" = 0 ]
    ;;
upgrade | rollback)
    install
    setup
    [ "$runtime" = docker ] || plant
    [ "$1 $runtime" != "upgrade docker" ] || older
    upgrade_to
    [ "$runtime" = docker ] || pruned
    [ ! -e "$state/dev.old" ] || devs "the upgrade"
    if [ "$1" = upgrade ]; then
        diff "$state/unit.before" "$state/unit.after" && echo "the upgrade left the unit as it was"
        ! grep -q SystemCallFilter hostbox/host/units.py ||
            check "the upgraded unit filters system calls" \
                "$(grep -q '^SystemCallFilter=' "$state/unit.after" && echo ok || echo missing)"
        checks
        if [ -e "$state/holders.old" ]; then
            newer
            measured
            rolled keep
        else
            deletes run held nap
            journal
        fi
    else
        rolled
    fi
    echo "$fails checks failed; this pass counted $vms boots on $runtime, the installer's included"
    [ "$fails" = 0 ]
    ;;
purge)
    if [ ! -e "$state/ours" ]; then
        [ ! -e /var/lib/hostbox ] || fail "this run installed nothing here, so the hostbox on this host is not its to purge"
        echo "nothing to purge" && exit 0
    fi
    id=$(cat "$state/install_id")
    if [ -e /opt/hostbox ]; then
        seen "the purge"
        for record in images built; do
            echo "/var/lib/hostbox/$record.json before the purge: $(sudo cat /var/lib/hostbox/$record.json 2>/dev/null || echo none)"
        done
        sudo hostbox host uninstall --purge --confirm "$(hostname)" >"$state/purge.log" 2>&1
        cat "$state/purge.log"
    fi
    touch "$state/purge.log"
    # The purge ends hostbox's dirty limits itself, record or none: nothing is run for
    # them here, and the engine's diff below compares them with what build found.
    check "the purge leaves no command to run for the dirty limits, which are $(dirty)" \
        "$(grep -q 'puts back now' "$state/purge.log" && echo 'it names one' || echo ok)"
    # What the purge says to remove by hand, run only for a container or an image that
    # was not on the engine when build listed it, so this run made it.
    for name in $(grep 'docker rm ' "$state/purge.log" | grep -o 'hostbox-hold-[a-z0-9-]*' | sort -u); do
        ours container "$name" && echo "as the purge says, for this run's: docker rm $name" &&
            drop container "$name" >/dev/null
    done
    for name in $(sed -n 's/^Kept .*Once nothing needs it: docker rmi \(.*\)\.$/\1/p' "$state/purge.log"); do
        ours image "$name" && echo "as the purge says, for this run's: docker rmi $name" &&
            drop image "$name" >/dev/null
    done
    # The one line for what this install's builds made, run as printed, where all it
    # names is this run's.
    line=$(grep -o 'docker rmi --no-prune .*' "$state/purge.log" | tail -n 1)
    named=${line#docker rmi --no-prune }
    theirs=$(for name in $named; do ours image "$name" || echo "$name"; done | paste -sd' ' -)
    if [ -z "$line" ]; then
        echo "the purge names no docker rmi --no-prune line"
    elif [ -n "$theirs" ]; then
        echo "not run, since it names what was on the engine before or is gone: $theirs"
    else
        echo "as the purge says: $line"
        # shellcheck disable=SC2086
        said=$(sudo docker rmi --no-prune $named 2>&1)
        code=$?
        left=$(for name in $named; do sudo docker image inspect "$name" >/dev/null 2>&1 && echo "$name"; done)
        check "the purge's docker rmi --no-prune line removes all $(echo "$named" | wc -w) it names" \
            "$([ "$code" = 0 ] && [ -z "$left" ] && echo ok || echo "exit $code, left $left: $said")"
    fi
    seen "the purge's commands"
    for path in /opt/hostbox /etc/hostbox /var/lib/hostbox /usr/local/bin/hostbox /run/hostbox \
        /{run,etc}/systemd/system.control/hostbox.slice.d/50-{MemoryMax,AllowedCPUs}.conf; do
        [ ! -e "$path" ] || fail "purge left $path"
    done
    [ -z "$(pgrep -x 'firecracker|jailer' || true)" ] || fail "purge left a Firecracker process"
    sudo docker version >/dev/null 2>&1 || fail "the engine does not answer, so what the purge left is unknown"
    left=$(sudo docker ps -aq --filter "label=hostbox.install=$id"
        sudo docker volume ls -q --filter "label=hostbox.install=$id")
    [ -z "$left" ] || fail "purge left Docker objects: $left"
    engine | diff "$before" - || fail "the engine or the dirty limits are not as build found them"
    [ "$fails" = 0 ] || fail "$fails checks failed"
    rm -f "$state/ours"
    echo "purged"
    ;;
*)
    fail "say a step: build, upgrade, rollback, or purge"
    ;;
esac
