#!/bin/bash
# The isolation suite against what the installer lays down, on a Linux host with KVM,
# from a checkout, on Firecracker, or on Docker with HOSTBOX_ISOLATION_RUNTIME=docker.
# Run each step as a user with passwordless sudo.
#   install: builds the release, on Firecracker with HOSTBOX_KERNEL and HOSTBOX_AGENT,
#     and installs it.
#   suite [ARGS]: runs every row of the runtime against the installed hostboxd, and each
#     control on a hostboxd of its own, then checks that the engine kept no image or
#     holder the suite made. ARGS go to pytest, as -k disk_fill does.
#   doctor: hostbox doctor --isolation, as the owner runs it, against the install.
#   booted: hostboxd is running, and the pool is mounted as the installer mounts it.
#   restart: an allowlist machine keeps its egress across a restart of hostboxd, the
#     host sees the proxy, and the machine is deleted within a minute.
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
    sudo env PATH="$PATH" HOME=/root "${vm[@]}" scripts/release.sh >out/release.log 2>&1 ||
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
    slots=$(sudo sed -n 's/^max_instances = //p' /etc/hostbox/config.toml)
    crowd=$(nproc)
    [ "$slots" -ge $((crowd + 3)) ] || fail "the pool holds $slots machines, and row 7 needs \
$((crowd + 3)): a neighbour, a third, and an attacker with a crowd that outnumber the CPUs"
    pool=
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
    sudo env "PATH=$bin:$PATH" HOME=/root PYTHONDONTWRITEBYTECODE=1 \
        HOSTBOX_ISOLATION_INSTALLED=1 HOSTBOX_ISOLATION_CONTROLS=1 HOSTBOX_ISOLATION_POOL=$pool \
        "HOSTBOX_ISOLATION_LAB={\"crowd\": $crowd}" \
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
    exit "${status:-0}"
    ;;
doctor)
    sudo hostbox doctor --isolation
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
    reach='curl -sS -o /dev/null -w %{http_code} https://pypi.org/simple/'
    sudo hostbox create --name "$name" --egress allowlist --allow pypi.org >/dev/null
    [ "$(sudo hostbox exec "$name" "$reach")" = 200 ] || fail "$name reached nothing"
    since=$(date '+%Y-%m-%d %H:%M:%S')
    sudo systemctl restart hostboxd
    for _ in $(seq 60); do sudo hostbox ls >/dev/null 2>&1 && break; sleep 1; done
    [ "$(sudo hostbox exec "$name" "$reach")" = 200 ] || fail "$name lost its egress"
    if [ "$runtime" = docker ]; then
        sudo docker ps --filter name=hostbox-egress- | grep -q hostbox-egress- ||
            fail "the proxy container is not running"
    else
        sudo ip netns list | grep -q '^hostbox-egress-' || fail "the host sees no proxy namespace"
    fi
    sleep 20
    ! sudo journalctl -u hostboxd --since "$since" | grep -i 'namespace\|cannot list' ||
        fail "hostboxd logged the lines above after the restart"
    begun=$(date +%s)
    sudo timeout 60 hostbox rm --yes "$name" >/dev/null || fail "$name did not go within 60 s"
    while sudo hostbox ls | grep -q "$name" || sudo ip netns list | grep -q '^hostbox-'; do
        [ $(($(date +%s) - begun)) -lt 60 ] || fail "$name is still there after 60 s"
        sleep 1
    done
    [ $(($(date +%s) - begun)) -le 60 ] || fail "$name took more than 60 s to go"
    echo "restarted: $name kept its egress, and it and its namespaces went in $(($(date +%s) - begun)) s"
    ;;
purge)
    sudo hostbox host uninstall --purge --confirm "$(hostname)"
    for path in /opt/hostbox /etc/hostbox /var/lib/hostbox /var/lib/hostbox-pool.img \
        /usr/local/bin/hostbox /sys/fs/cgroup/hostbox.slice /run/hostbox; do
        [ ! -e "$path" ] || fail "purge left $path"
    done
    [ -z "$(losetup -a | grep hostbox || true)" ] || fail "purge left a loop device"
    [ -z "$(pgrep -x 'firecracker|jailer' || true)" ] || fail "purge left a Firecracker process"
    sudo rm -rf out/release
    echo "purged: no hostbox path, loop device, or Firecracker process is left"
    ;;
*)
    fail "say a step: install, suite, doctor, booted, restart, or purge"
    ;;
esac
