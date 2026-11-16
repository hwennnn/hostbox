#!/bin/sh
# The Firecracker isolation suite against what the installer lays down, on a Linux
# host with KVM, from a checkout. Run each step as a user with passwordless sudo.
#   install: builds the release with HOSTBOX_KERNEL and HOSTBOX_AGENT, installs it.
#   suite [ARGS]: runs every Firecracker row against the installed hostboxd, and each
#     control on a hostboxd of its own. ARGS go to pytest, as -k disk_fill does.
#   booted: hostboxd is running, and the pool is mounted as the installer mounts it.
#   restart: an allowlist machine keeps its egress across a restart of hostboxd, the
#     host sees the proxy namespace, and the machine is deleted within a minute.
#   purge: removes hostbox with --purge, and checks that nothing is left.
set -eu

fail() {
    echo "installed-isolation: $1" >&2
    exit 1
}

case "${1:-}" in
install)
    echo "/var/lib is $(findmnt -no FSTYPE -T /var/lib)"
    [ ! -e /var/lib/hostbox ] || fail "/var/lib/hostbox exists: start from a host without hostbox"
    sudo rm -rf out/release
    mkdir -p out
    # shellcheck disable=SC2024
    sudo env PATH="$PATH" HOME=/root HOSTBOX_KERNEL="$HOSTBOX_KERNEL" \
        HOSTBOX_AGENT="$HOSTBOX_AGENT" scripts/release.sh >out/release.log 2>&1 ||
        fail "the release failed: $(tail -n 5 out/release.log)"
    # A Lima VM on a Mac is a guest of Apple's hypervisor, where the installer picks Docker.
    sudo sh out/release/install.sh --from out/release/hostbox-*.tar.gz --runtime firecracker --yes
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
    sudo env "PATH=$bin:$PATH" HOME=/root PYTHONDONTWRITEBYTECODE=1 \
        HOSTBOX_ISOLATION_INSTALLED=1 HOSTBOX_ISOLATION_CONTROLS=1 \
        "HOSTBOX_ISOLATION_LAB={\"crowd\": $crowd}" \
        .venv/bin/python -m pytest -v -rs -p no:cacheprovider -m kvm \
        -k firecracker tests/isolation/test_attacks.py "$@"
    ;;
booted)
    [ "$(systemctl is-active hostboxd)" = active ] || fail "hostboxd is not running"
    kind=$(findmnt -no FSTYPE /var/lib/hostbox) || fail "nothing is mounted at /var/lib/hostbox"
    options=$(findmnt -no OPTIONS /var/lib/hostbox)
    echo "pool: $kind $options, from $(findmnt -no SOURCE /var/lib/hostbox)"
    [ "$kind" = xfs ] || fail "the pool is $kind, not XFS"
    case ",$options," in *,prjquota,*) ;; *) fail "the pool has no prjquota" ;; esac
    case ",$options," in *,nosuid,*) ;; *) fail "the pool is not nosuid" ;; esac
    case ",$options," in *,nodev,*) fail "the pool is nodev, and the jailer needs dev" ;; esac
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
    sudo ip netns list | grep -q '^hostbox-egress-' || fail "the host sees no proxy namespace"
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
        /usr/local/bin/hostbox /sys/fs/cgroup/hostbox.slice; do
        [ ! -e "$path" ] || fail "purge left $path"
    done
    [ -z "$(losetup -a | grep hostbox || true)" ] || fail "purge left a loop device"
    [ -z "$(pgrep -x 'firecracker|jailer' || true)" ] || fail "purge left a Firecracker process"
    sudo rm -rf out/release
    echo "purged: no hostbox path, loop device, or Firecracker process is left"
    ;;
*)
    fail "say a step: install, suite, booted, restart, or purge"
    ;;
esac
