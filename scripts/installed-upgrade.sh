#!/bin/bash
# An upgrade of a real install with machines on it, on a Linux host, with KVM for the
# Firecracker runtime, or on Docker with HOSTBOX_UPGRADE_RUNTIME=docker.
# Run each step from a checkout, the release under test, as a user with passwordless
# sudo, with the release to upgrade from unpacked at OLD (default ../old).
#   build: builds both releases, with HOSTBOX_KERNEL and HOSTBOX_AGENT on Firecracker,
#     the one here with its patch version one past OLD's, in a scratch copy, so that it
#     is an upgrade. On Docker its base gets one more label, so the upgrade brings a new
#     base. The template images the builds leave in the engine go, as a host has none.
#   upgrade: installs OLD, makes a running, a stopped, and a suspended machine and a
#     snapshot, upgrades, and checks each of them, a new machine, and the journal. On
#     Docker the third machine stays running if the runtime refuses to suspend it. On
#     Firecracker a rootfs that nothing names, as one two upgrades old is, must go, and
#     the old release's, which held and its snapshot name and a rollback needs, stay.
#   rollback: the same setup, upgrades, makes a machine, and rolls back.
#   purge: removes hostbox with --purge.
# A check that fails prints FAIL and the step exits 1 after the rest have run.
set -u

old=${OLD:-../old}
state=$old/../state
runtime=${HOSTBOX_UPGRADE_RUNTIME:-firecracker}
fails=0
vms=1
fail() {
    echo "installed-upgrade: $1" >&2
    exit 1
}
check() {
    if [ "$2" = ok ]; then echo "PASS $1"; else echo "FAIL $1: $2"; fails=$((fails + 1)); fi
}
hb() {
    case "$1" in create | start | resume) vms=$((vms + 1)) ;; esac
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
container() { sudo docker inspect -f '{{.Id}} {{.State.StartedAt}}' "hostbox-$(field "$1" "['id']")"; }
build() {
    sudo rm -rf "$1/out/release"
    mkdir -p "$1/out"
    vm=()
    [ "$runtime" = docker ] || vm=(HOSTBOX_KERNEL="$HOSTBOX_KERNEL" HOSTBOX_AGENT="$HOSTBOX_AGENT")
    # shellcheck disable=SC2024
    (cd "$1" && sudo env PATH="$PATH" HOME=/root HOSTBOX_OLD_SNAPSHOT=1 "${vm[@]}" scripts/release.sh >out/release.log 2>&1) ||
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
    sudo sh "$old/out/release/install.sh" --from "$(tarball "$old")" --runtime "$runtime" >"$state/install.log" 2>&1 ||
        fail "the install of $(version_of "$old") failed: $(tail -n 5 "$state/install.log")"
    echo "installed $(version_of "$old"): $(hb host status | head -n 1)"
    sudo cat /etc/hostbox/install_id >"$state/install_id"
    hb host status | grep -q "runtime $runtime" || fail "$old installed without \
$runtime, and this is the $runtime upgrade: on Firecracker its release must carry Firecracker"
    unit before
}

setup() {
    echo "value-$$" | hb secrets set KEY --host pypi.org >/dev/null || fail "no secret"
    hb create --name run --egress allowlist --allow pypi.org --secret KEY >/dev/null ||
        fail "run did not start"
    in_guest run 'echo kept > /data/home/kept; cat /proc/sys/kernel/random/boot_id' \
        >"$state/run.boot"
    [ "$runtime" = firecracker ] || container run >"$state/run.boot"
    hb jobs start run 'echo $$ > /data/home/pid; exec sleep 100000' >/dev/null
    sleep 2
    in_guest run 'cut -d" " -f22 /proc/$(cat /data/home/pid)/stat' >"$state/run.began"
    hb create --name held >/dev/null || fail "held did not start"
    in_guest held 'echo kept > /data/home/kept' >/dev/null
    hb stop held >/dev/null || fail "held did not stop"
    hb snapshot save held --name held-saved >/dev/null || fail "no snapshot of held"
    hb create --name nap >/dev/null || fail "nap did not start"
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
    (while :; do
        code=$(curl -s -m 1 -o /dev/null -w '%{http_code}' http://127.0.0.1:8817/healthz)
        echo "$(date +%s.%N) $code"
        sleep 0.2
    done) >"$state/healthz" &
    poll=$!
    sum=$(sha256sum "$next" | cut -d' ' -f1)
    sudo hostbox host upgrade --from "$next" --sha256 "$sum" >"$state/upgrade.log" 2>&1
    done=$?
    sleep 2
    kill "$poll"
    cat "$state/upgrade.log"
    gap=$(awk '$2 != 200 { if (!s) s = $1 } $2 == 200 && s { g = $1 - s; if (g > m) m = g; s = 0 }
        END { if (s) m = -1; printf "%.1f", m }' "$state/healthz")
    echo "healthz did not answer for $gap s"
    check "the upgrade exits 0" "$([ "$done" = 0 ] && echo ok || echo "exit $done")"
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
    hb create --name fresh >/dev/null 2>"$state/said"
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
    deletes run held nap copy
    journal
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
    hb create --name later >/dev/null 2>&1 || check "later starts on the upgrade" "no"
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
    if [ "$runtime" = docker ]; then
        hb create --name back >/dev/null 2>"$state/said"
        got=$(field back "['template']['version']" 2>&1)
        check "a new machine gets $was's base $(base_of "$old") back" \
            "$([ "$got" = "$(base_of "$old")" ] && echo ok || echo "$got $(cat "$state/said")")"
        deletes back
    fi
    check "the unit after the rollback is the one before" \
        "$(cmp -s "$state/unit.before" "$state/unit.rolled" && echo ok ||
            diff "$state/unit.before" "$state/unit.rolled" | head -n 5)"
    deletes run held nap
    journal
    [ "$runtime" = docker ] || return 0
    # The host still holds the new base, so this upgrade loads nothing.
    next=$(tarball .)
    sudo hostbox host upgrade --from "$next" --sha256 "$(sha256sum "$next" | cut -d' ' -f1)" \
        >"$state/again.log" 2>&1 && again=ok || again=$(tail -n 3 "$state/again.log")
    check "the upgrade again after the rollback exits 0" "$again"
    hb create --name again >/dev/null 2>"$state/said"
    got=$(field again "['template']['version']" 2>&1)
    check "after it a new machine gets the new base $(base_of .)" \
        "$([ "$got" = "$(base_of .)" ] && echo ok || echo "$got $(cat "$state/said")")"
    deletes again
    # Back once more, so the purge that follows is the old release's own.
    sudo hostbox host upgrade --rollback --yes >"$state/rollback2.log" 2>&1 && again=ok ||
        again=$(tail -n 3 "$state/rollback2.log")
    check "a second rollback exits 0" "$again"
    check "host status names $was" "$(hb host status | grep -q "$was" && echo ok ||
        hb host status | head -n 1)"
}

case "${1:-}" in
build)
    from=$(version_of "$old")
    next=$(echo "$from" | awk -F. '{ $NF = $NF + 1 } 1' OFS=.)
    sed -i "0,/^version = \".*\"/s//version = \"$next\"/" pyproject.toml
    [ "$runtime" = firecracker ] || echo 'LABEL hostbox.upgrade=1' >>templates/base/Dockerfile
    build "$old" && build .
    echo "built $from from $old and $next here"
    if [ "$runtime" = docker ]; then
        [ "$(base_of "$old")" != "$(base_of .)" ] || fail "both releases carry base $(base_of .)"
        echo "base $(base_of "$old") in $from, $(base_of .) in $next"
    fi
    # The two builds left their bases in this engine, where a real host has only
    # what its tarball loads. These two images and no other.
    sudo docker image rm -f "$(base_of "$old")" "$(base_of .)" >/dev/null
    ;;
upgrade | rollback)
    install
    setup
    [ "$runtime" = docker ] || plant
    upgrade_to
    [ "$runtime" = docker ] || pruned
    if [ "$1" = upgrade ]; then
        diff "$state/unit.before" "$state/unit.after" && echo "the upgrade left the unit as it was"
        ! grep -q SystemCallFilter hostbox/host/units.py ||
            check "the upgraded unit filters system calls" \
                "$(grep -q '^SystemCallFilter=' "$state/unit.after" && echo ok || echo missing)"
        checks
    else
        rolled
    fi
    echo "$fails checks failed; this pass started $vms machines on $runtime"
    [ "$fails" = 0 ]
    ;;
purge)
    if [ ! -e "$state/ours" ]; then
        [ ! -e /var/lib/hostbox ] || fail "this run installed nothing here, so the hostbox on this host is not its to purge"
        echo "nothing to purge" && exit 0
    fi
    id=$(cat "$state/install_id")
    [ ! -e /opt/hostbox ] || sudo hostbox host uninstall --purge --confirm "$(hostname)"
    for path in /opt/hostbox /etc/hostbox /var/lib/hostbox /usr/local/bin/hostbox /run/hostbox; do
        [ ! -e "$path" ] || fail "purge left $path"
    done
    [ -z "$(pgrep -x 'firecracker|jailer' || true)" ] || fail "purge left a Firecracker process"
    sudo docker version >/dev/null 2>&1 || fail "the engine does not answer, so what the purge left is unknown"
    left=$(sudo docker ps -aq --filter "label=hostbox.install=$id"
        sudo docker volume ls -q --filter "label=hostbox.install=$id"
        for v in "$(base_of "$old")" "$(base_of .)"; do sudo docker image inspect "$v" >/dev/null 2>&1 && echo "$v"; done)
    [ -z "$left" ] || fail "purge left Docker objects: $left"
    rm -f "$state/ours"
    echo "purged"
    ;;
*)
    fail "say a step: build, upgrade, rollback, or purge"
    ;;
esac
