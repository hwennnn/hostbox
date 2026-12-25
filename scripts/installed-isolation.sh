#!/bin/bash
# The isolation suite against what the installer lays down, on a Linux host with KVM,
# from a checkout, on Firecracker, or on Docker with HOSTBOX_ISOLATION_RUNTIME=docker.
# Run each step as a user with passwordless sudo.
#   install: builds the release, on Firecracker with HOSTBOX_KERNEL and HOSTBOX_AGENT,
#     and installs it.
#   suite [ARGS]: runs every row of the runtime against the installed hostboxd, and each
#     control on a hostboxd of its own, then checks that the engine kept no image or
#     holder the suite made, and that /run/netns is mounted as it was. ARGS go to pytest, as -k disk_fill does. Its last line
#     from pytest counts the rows held, failed, unproven, and skipped, and the controls
#     harmed, failed, unshown, and skipped. HOSTBOX_ISOLATION_STRICT=1 fails the step on
#     an unproven row, an unshown control, or a row skipped for want of room, as for a
#     release's evidence.
#   doctor: hostbox doctor --isolation, as the owner runs it, against the install. A
#     verdict of unproven passes the step, unless HOSTBOX_ISOLATION_STRICT=1.
#   booted: hostboxd is running, and the pool is mounted as the installer mounts it.
#   restart: an allowlist machine keeps its egress across a restart of hostboxd, each
#     ask a HEAD request that pypi.org answers with 200 through the proxy, the host
#     sees the proxy namespace on Firecracker, and on Docker the guest, asked from
#     outside hostbox throughout, never misses an answer. The machine is deleted
#     within a minute, and on a failure too.
#   proxy-restart [BOUND]: on Docker, the engine restarts the proxy three times under an
#     allowlist machine, which asks an allowed and a refused host from outside hostbox
#     throughout. Each time the allowed host answers a HEAD request within BOUND
#     seconds of the proxy's start, 3 by default, and the refused host is never tunnelled
#     to or answered. A failed step keeps the probe's answers in a file it names.
#   purge: removes hostbox with --purge, and checks that nothing is left.
set -eu
runtime=${HOSTBOX_ISOLATION_RUNTIME:-firecracker}

fail() {
    echo "installed-isolation: $1" >&2
    exit 1
}
mark() {
    [ "$runtime" = docker ] && echo isolation || echo kvm
}

case "${1:-}" in
install)
    echo "/var/lib is $(findmnt -no FSTYPE -T /var/lib)"
    [ ! -e /var/lib/hostbox ] || fail "/var/lib/hostbox exists: start from a host without hostbox"
    sudo rm -rf out/release
    mkdir -p out
    vm=()
    [ "$runtime" = docker ] || vm=(HOSTBOX_KERNEL="$HOSTBOX_KERNEL" HOSTBOX_AGENT="$HOSTBOX_AGENT")
    # shellcheck disable=SC2024
    sudo env PATH="$PATH" HOME=/root HOSTBOX_OLD_SNAPSHOT=1 HOSTBOX_RELEASE_TREE=1 "${vm[@]}" scripts/release.sh >out/release.log 2>&1 ||
        fail "the release failed: $(tail -n 5 out/release.log)"
    # A Lima VM on a Mac is a guest of Apple's hypervisor, where the installer picks Docker.
    sudo sh out/release/install.sh --from out/release/hostbox-*.tar.gz --runtime "$runtime" --yes
    ;;
suite)
    shift
    bin=$(dirname "$(readlink -f /usr/local/bin/hostbox)")
    if [ ! -d .venv ]; then
        tar -xzf out/release/hostbox-*.tar.gz -C out --strip-components=1 --wildcards '*/uv'
        out/uv sync --locked --quiet
    fi
    # Row 7 itself skips, naming what it needs, where the pool's slots or disk budget
    # cannot hold its crowd, as hostbox doctor --isolation does.
    crowd=$(nproc)
    pool= netns=$(findmnt -n /run/netns) || true
    if [ "$runtime" = docker ]; then
        # The controls' own hostboxd limits disks on a pool of its own, and never on the
        # installed one, whose project ids it would share.
        pool=/var/tmp/hostbox-isolation-pool
        sudo truncate -s 4G "$pool.img"
        device=$(sudo losetup --direct-io=on -f --show "$pool.img")
        sudo mkfs.xfs -q "$device"
        sudo mkdir -p "$pool"
        sudo mount -o prjquota,nosuid,nodev "$device" "$pool"
    fi
    # The rigs call debugfs, ip, and nft, which a non-root user's PATH on Debian lacks,
    # and keep a control's jails off /tmp, which Debian 13 mounts nodev.
    rigs=$(sudo mktemp -d /var/tmp/hostbox-isolation.XXXXXXXX) && [ -n "$rigs" ] ||
        fail "no folder for the rigs could be made under /var/tmp"
    trap 'sudo rm -rf "$rigs"' EXIT
    trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM
    sudo env "PATH=$bin:/usr/local/sbin:/usr/sbin:/sbin:$PATH" HOME=/root TMPDIR=$rigs \
        PYTHONDONTWRITEBYTECODE=1 \
        HOSTBOX_ISOLATION_INSTALLED=1 HOSTBOX_ISOLATION_CONTROLS=1 HOSTBOX_ISOLATION_POOL=$pool \
        "HOSTBOX_ISOLATION_LAB={\"crowd\": $crowd}" \
        "HOSTBOX_ISOLATION_STRICT=${HOSTBOX_ISOLATION_STRICT:-}" \
        .venv/bin/python -m pytest -v -rsP -p no:cacheprovider -m "$(mark)" \
        -k "$runtime" tests/isolation/test_attacks.py "$@" || status=1
    if [ -n "$pool" ]; then
        sudo umount "$pool"
        sudo losetup -d "$device"
        sudo rm -rf "$pool" "$pool.img"
    fi
    if [ "$runtime" = docker ]; then
        held=$(sudo docker ps -a --filter label=hostbox.hold --format '{{.Names}}') ||
            fail "the engine did not list its containers, so what the suite left is not known"
        made=$(sudo docker images --format '{{.Repository}}') ||
            fail "the engine did not list its images, so what the suite left is not known"
        left=$(printf '%s\n' "$held" | grep isolation-;
            printf '%s\n' "$made" | grep '^hostbox-template-isolation-') || true
    else
        left=$(sudo find /var/lib/hostbox/templates -name 'isolation-*')
    fi
    [ -z "$left" ] || fail "the suite left on the host: $left"
    now=$(findmnt -n /run/netns) || true
    # On a fresh boot the installed hostboxd's first namespace mounts it, and records the boot.
    # One mount, so none the suite made stacks on hostboxd's.
    [ "$now" = "$netns" ] || { [ -z "$netns" ] && [ "$(printf '%s\n' "$now" | wc -l)" -eq 1 ] &&
        sudo grep -qxF "$(cat /proc/sys/kernel/random/boot_id)" /var/lib/hostbox/netns-mount; } ||
        fail "the suite left /run/netns as ${now:-unmounted}, not ${netns:-unmounted}"
    exit "${status:-0}"
    ;;
doctor)
    # hostbox doctor exits 6 when no row failed and a row was not shown held.
    sudo hostbox doctor --isolation || status=$?
    if [ "${status:-0}" = 6 ] && [ "${HOSTBOX_ISOLATION_STRICT:-}" != 1 ]; then
        status=0
    fi
    exit "${status:-0}"
    ;;
booted)
    [ "$(systemctl is-active hostboxd)" = active ] || fail "hostboxd is not running"
    kind=$(findmnt -no FSTYPE /var/lib/hostbox) || fail "nothing is mounted at /var/lib/hostbox"
    options=$(findmnt -no OPTIONS /var/lib/hostbox)
    echo "pool: $kind $options, from $(findmnt -no SOURCE /var/lib/hostbox)"
    [ "$kind" = xfs ] || fail "the pool is $kind, not XFS"
    case ",$options," in *,prjquota,*) ;; *) fail "the pool has no prjquota" ;; esac
    case ",$options," in *,nosuid,*) ;; *) fail "the pool is not nosuid" ;; esac
    case "$runtime,$options," in
    firecracker*,nodev,*) fail "the pool is nodev, and the jailer needs dev" ;;
    docker*,nodev,*) ;;
    docker*) fail "the pool is not nodev" ;;
    esac
    sudo hostbox host status | head -n 1
    ;;
restart)
    name=restart-$$
    # A HEAD, so the reach ends at the host's answer and not 49 MB of body later.
    reach='curl -sS -I --max-time 10 -o /dev/null -w %{http_code} https://pypi.org/simple/'
    made=$name probes=$(mktemp -d)
    left() {
        [ ! -e "$probes/pid" ] || kill "$(cat "$probes/pid")" 2>/dev/null || true
        rm -rf "$probes"
        [ -z "$made" ] || sudo hostbox rm --yes "$made" >/dev/null 2>&1 ||
            echo "installed-isolation: $made may be left: sudo hostbox rm --yes $made" >&2
    }
    trap left EXIT
    sudo hostbox create --name "$name" --egress allowlist --allow pypi.org >/dev/null
    [ "$(sudo hostbox exec "$name" "$reach")" = 200 ] || fail "$name reached nothing"
    if [ "$runtime" = docker ]; then
        # The engine runs the guest and the proxy whether or not hostboxd is up, so the
        # guest is asked from outside hostbox, every moment from before the restart to
        # 20 s after it, and any answer but 200 is a gap.
        id=$(sudo hostbox get "$name" --json | sed -n 's/^  "id": "\(.*\)",$/\1/p')
        guest=$(sudo docker ps -q --filter "label=hostbox.machine=$id")
        [ -n "$guest" ] || fail "the engine runs no container for $name ($id)"
        proxy=$(sudo docker ps -q --filter name=hostbox-egress-)
        [ "$(printf '%s\n' "$proxy" | grep -c .)" = 1 ] || fail "not one proxy runs: $proxy"
        was=$(sudo docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$proxy")
        while :; do
            sudo docker exec "$guest" sh -c "$reach" || true
            echo
            sleep 0.2
        done >"$probes/said" 2>&1 &
        echo $! >"$probes/pid"
        for _ in $(seq 60); do [ "$(grep -cx 200 "$probes/said")" -lt 3 ] || break; sleep 1; done
        [ "$(grep -cx 200 "$probes/said")" -ge 3 ] || fail "$name reached nothing from outside hostbox"
    fi
    since=$(date '+%Y-%m-%d %H:%M:%S')
    sudo systemctl restart hostboxd
    for _ in $(seq 60); do sudo hostbox ls >/dev/null 2>&1 && break; sleep 1; done
    [ "$(sudo hostbox exec "$name" "$reach")" = 200 ] || fail "$name lost its egress"
    [ "$runtime" = docker ] ||
        sudo ip netns list | grep -q '^hostbox-egress-' || fail "the host sees no proxy namespace"
    sleep 20
    ! sudo journalctl -u hostboxd --since "$since" | grep -i 'namespace\|cannot list' ||
        fail "hostboxd logged the lines above after the restart"
    kept="kept its egress"
    if [ "$runtime" = docker ]; then
        kill "$(cat "$probes/pid")" && rm "$probes/pid"
        asked=$(grep -c . "$probes/said")
        ! grep -vx 200 "$probes/said" ||
            fail "$name lost its egress while hostboxd restarted: the lines above, of $asked asks"
        now=$(sudo docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$proxy" 2>/dev/null) || true
        if [ "$now" = "$was" ]; then
            kept="$kept through the same proxy"
        else
            kept="$kept through a proxy replaced from $was to ${now:-none}"
        fi
        kept="$kept, 200 to all $asked asks from outside hostbox"
    fi
    begun=$(date +%s)
    sudo timeout 60 hostbox rm --yes "$name" >/dev/null || fail "$name did not go within 60 s"
    held() {
        # A listing that fails proves nothing went, so it counts as still held.
        local found
        if [ "$runtime" = docker ]; then
            found=$(sudo docker ps -aq --filter "label=hostbox.machine=$id" &&
                sudo docker network ls -q --filter "label=hostbox.machine=$id") || return 0
            [ -n "$found" ]
        else
            found=$(sudo ip netns list) || return 0
            printf '%s\n' "$found" | grep -q '^hostbox-'
        fi
    }
    while sudo hostbox ls | grep -q "$name" || held; do
        [ $(($(date +%s) - begun)) -lt 60 ] || fail "$name is still there after 60 s"
        sleep 1
    done
    [ $(($(date +%s) - begun)) -le 60 ] || fail "$name took more than 60 s to go"
    made=
    echo "restarted: $name $kept, and it and what the engine held for it went in $(($(date +%s) - begun)) s"
    ;;
proxy-restart)
    [ "$runtime" = docker ] || fail "proxy-restart is a step on Docker"
    bound=${2:-3} name=proxy-$$ probes=$(mktemp -d)
    made=$name
    gone() {
        local ended=$?
        [ ! -e "$probes/pid" ] || kill "$(cat "$probes/pid")" 2>/dev/null || true
        if [ "$ended" = 0 ]; then
            rm -rf "$probes"
        else
            echo "installed-isolation: the probe's answers are kept in $probes/said" >&2
        fi
        [ -z "$made" ] || sudo hostbox rm --yes "$made" >/dev/null 2>&1 ||
            echo "installed-isolation: $made may be left: sudo hostbox rm --yes $made" >&2
    }
    trap gone EXIT
    sudo hostbox create --name "$name" --egress allowlist --allow pypi.org >/dev/null
    id=$(sudo hostbox get "$name" --json | sed -n 's/^  "id": "\(.*\)",$/\1/p')
    guest=$(sudo docker ps -q --filter "label=hostbox.machine=$id")
    proxy=$(sudo docker ps -q --filter name=hostbox-egress-)
    [ -n "$guest" ] && [ "$(printf '%s\n' "$proxy" | grep -c .)" = 1 ] ||
        fail "not one guest ($guest) and one proxy ($proxy) run"
    # The allowed ask is a HEAD, so its end is the host's answer and not the 49 MB of
    # pypi.org/simple/. Each line is the end, both answers, and the allowed ask's start.
    # shellcheck disable=SC2016
    asks='ask() { curl -s --max-time 5 -o /dev/null -w "%{http_code}/%{http_connect}" "$@"; }
while :; do s=$(date +%s.%N); a=$(ask -I https://pypi.org/simple/); t=$(date +%s.%N)
echo "$t $a $(ask https://example.com/) $s"; done'
    # shellcheck disable=SC2024
    sudo docker exec "$guest" sh -c "$asks" >"$probes/said" 2>&1 &
    echo $! >"$probes/pid"
    for _ in $(seq 60); do grep -q ' 200/' "$probes/said" && break; sleep 1; done
    grep -q ' 200/' "$probes/said" || fail "$name reached nothing: $(tail -n 3 "$probes/said")"
    for run in 1 2 3; do
        sudo docker restart -t 0 "$proxy" >/dev/null
        started=$(date -d "$(sudo docker inspect -f '{{.State.StartedAt}}' "$proxy")" +%s.%N)
        for _ in $(seq 60); do
            awk -v t="$started" '$1 > t && $2 ~ /^200/' "$probes/said" | grep -q . && break
            sleep 1
        done
        awk -v t="$started" -v run="$run" -v bound="$bound" '
            $1 > t && $2 ~ /^200/ { took = $1 - t; exit }
            END { if (took == "") { print "run " run ": nothing answered in 60 s"; exit 1 }
                  printf "run %s: allowed again %.2f s after the proxy started\n", run, took
                  exit took > bound }' "$probes/said" || status=1
        sleep 3
    done
    kill "$(cat "$probes/pid")" && rm "$probes/pid"
    echo "asked: $(grep -c . "$probes/said") times; answers: $(cut -d' ' -f2-3 "$probes/said" |
        sort | uniq -c | tr -s ' \n' ' ')"
    ! awk '$3 ~ /^200|\/200$/' "$probes/said" | grep . || fail "a refused host answered, above"
    [ -z "${status:-}" ] || fail "an allowed host stayed refused past $bound s"
    ;;
purge)
    sudo hostbox host uninstall --purge --confirm "$(hostname)"
    for path in /opt/hostbox /etc/hostbox /var/lib/hostbox /var/lib/hostbox-pool.img \
        /usr/local/bin/hostbox /sys/fs/cgroup/hostbox.slice /run/hostbox \
        /{run,etc}/systemd/system.control/hostbox.slice.d/50-{MemoryMax,AllowedCPUs}.conf; do
        [ ! -e "$path" ] || fail "purge left $path"
    done
    [ -z "$(losetup -a | grep hostbox || true)" ] || fail "purge left a loop device"
    [ -z "$(pgrep -x 'firecracker|jailer' || true)" ] || fail "purge left a Firecracker process"
    sudo rm -rf out/release
    echo "purged: no hostbox path, slice drop-in, loop device, or Firecracker process is left"
    ;;
*)
    fail "say a step: install, suite, doctor, booted, restart, proxy-restart, or purge"
    ;;
esac
