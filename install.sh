#!/bin/sh
# make release stamps the two values below. All the logic is in hostbox/host/.
# The body is one function called on the last line, so a download cut short runs nothing.
set -eu

VERSION=@VERSION@
SHA256=@SHA256@

stop() {
    echo "hostbox: $1" >&2
    exit 1
}

check() {
    if command -v sha256sum >/dev/null; then sha256sum --check --quiet -; else shasum -a 256 --check --quiet -; fi
}

listed() {
    awk -v name="$(basename "$1")" '$2 == name { print $1; found = 1 } END { exit !found }' "$sums"
}

linux_preflight() {
    [ "$(id -u)" -eq 0 ] || stop "run as root, with sudo"
    [ -d /run/systemd/system ] || stop "no systemd: v1 supports systemd only"
    for controller in memory pids cpu io; do
        grep -qw "$controller" /sys/fs/cgroup/cgroup.controllers 2>/dev/null ||
            stop "no cgroup v2 $controller controller: every limit is a cgroup v2 limit"
    done
    case "$(uname -m)" in
        x86_64 | aarch64) ;;
        *) stop "$(uname -m) is not x86_64 or aarch64" ;;
    esac
}

mac_preflight() {
    [ "$(id -u)" -ne 0 ] || stop "on a Mac this runs without sudo: what it makes lives under your home"
    client=$(dirname "$tarball")/hostbox-$VERSION-client-darwin-$(uname -m | sed 's/x86_64/amd64/').tar.gz
    [ -f "$client" ] || stop "no $(basename "$client") beside $tarball"
    opt=$HOME/.hostbox/opt/$VERSION
    then=$opt/venv/bin/hostbox
    link=$HOME/.local/bin/hostbox
    if [ -e "$link" ] || [ -L "$link" ]; then
        case "$(readlink "$link" 2>/dev/null)" in
            "$HOME/.hostbox/opt/"*) ;;
            *) stop "$link is not hostbox's own: move it away, then run this again" ;;
        esac
    fi
    want=
    for word in "$@"; do
        [ "${last:-}" = --sha256 ] && want=$word
        last=$word
    done
    case " $* " in *" --client "*) then=: ;; esac
    path="; add $HOME/.local/bin to PATH"
    case ":$PATH:" in *":$HOME/.local/bin:"*) path= ;; esac
}

main() {
# preflight: nothing above the end of this block changes the machine
[ "${1:-}" = --from ] && [ -n "${2:-}" ] ||
    stop "no download address yet: sudo sh install.sh --from hostbox-$VERSION-linux-<arch>.tar.gz"
[ -f "$2" ] || stop "no release at $2"
tarball=$2
sums=$(dirname "$2")/SHA256SUMS
[ -f "$sums" ] || stop "no SHA256SUMS beside $2"
shift 2
platform=$(uname -s)
case $platform in
    Darwin) mac_preflight "$@" ;;
    *) platform=Linux && linux_preflight ;;
esac
# preflight: end

# On disk: a tmpfs /tmp would hold the unpack in the memory the pool is sized from.
# TMPDIR, which sudo drops unless kept, names another where /var/tmp is noexec.
work=$(mktemp -d "${TMPDIR:-/var/tmp}/hostbox.XXXXXXXX")
trap 'rm -rf "$work"' EXIT
# dash runs no EXIT trap when a signal ends it, as a dropped session's SIGHUP does.
trap 'exit 129' HUP
trap 'exit 143' TERM
echo "$SHA256  $sums" | check
digest=$(listed "$tarball")
echo "$digest  $tarball" | check
umask 022
"$platform" "$@"
}

Linux() {
# Before the unpack: the pool is sized from memory as it was before the install wrote.
HOSTBOX_MEMINFO=$(cat /proc/meminfo)
export HOSTBOX_MEMINFO
tar --no-same-owner --no-same-permissions -xzf "$tarball" -C "$work" --strip-components=1
"$work/uv" venv --quiet --cache-dir "$work/cache" --python "$work/python/bin/python3" \
    "$work/venv"
"$work/uv" pip install --quiet --cache-dir "$work/cache" --python "$work/venv/bin/python" \
    --no-index --find-links "$work/wheels" hostbox
"$work/venv/bin/hostbox" host install --from "$tarball" --sha256 "$digest" "$@"
}

# The venv's paths are absolute, so the client is unpacked where it stays.
Darwin() {
echo "${want:-$digest}  $tarball" | check
echo "$(listed "$client")  $client" | check
rm -rf "$opt"
mkdir -p "$opt" "$HOME/.local/bin"
tar --no-same-owner --no-same-permissions -xzf "$client" -C "$opt" --strip-components=1
"$opt/python/bin/python3" -m venv --without-pip "$opt/venv"
"$opt/python/bin/python3" -m pip --python "$opt/venv/bin/python" install --quiet \
    --no-index --find-links "$opt/wheels" hostbox
ln -sfn "$opt/venv/bin/hostbox" "$link"
find "$HOME/.hostbox/opt" -mindepth 1 -maxdepth 1 -name '[0-9]*.*' ! -name "$VERSION" -exec rm -rf {} +
echo "hostbox: the client is $HOME/.local/bin/hostbox$path" >&2
"$then" host install --from "$tarball" --sha256 "$digest" "$@"
}

main "$@"
