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
    root=$HOME/.hostbox/opt
    link=$HOME/.local/bin/hostbox
    previous=
    if [ -e "$link" ] || [ -L "$link" ]; then
        previous=$(readlink "$link" 2>/dev/null || :)
        old=${previous%/venv/bin/hostbox}
        if [ "$previous" != "$old/venv/bin/hostbox" ] ||
           [ "${old%/*}" != "$root" ] || [ -L "$old" ] ||
           ! printf '%s\n' "${old##*/}" | grep -Eq '^[0-9]+[.][0-9]+[.][0-9]+[a-zA-Z0-9._-]*$' ||
           [ ! -x "$old/python/bin/python3" ] || [ ! -f "$previous" ]; then
            stop "$link is not hostbox's own: move it away, then run this again"
        fi
    fi
    want=
    for word in "$@"; do
        [ "${last:-}" = --sha256 ] && want=$word
        last=$word
    done
    client_only=no
    case " $* " in *" --client "*) client_only=yes ;; esac
    path="; add $HOME/.local/bin to PATH"
    case ":$PATH:" in *":$HOME/.local/bin:"*) path= ;; esac
}

# Keep the previous client callable while the replacement builds at its final path.
prepare_client() {
    mkdir -p "$root" "$HOME/.local/bin"
    swap=
    saved=
    plist=$HOME/Library/LaunchAgents/hostbox.plist
    domain=gui/$(id -u)
    opt=$(mktemp -d "$root/$VERSION.XXXXXXXX")
    trap 'discard_client; rm -rf "$work"' EXIT
    swap=$(mktemp -d "$HOME/.local/bin/.hostbox.XXXXXXXX")
    then=$opt/venv/bin/hostbox
    ln -s "$then" "$swap/new"
    if [ -n "$previous" ]; then ln -s "$previous" "$swap/old"; fi
    if [ "$client_only" = yes ]; then then=:; fi
}

login_state() {
    if launchctl print "$domain/hostbox" >/dev/null 2>&1; then
        echo loaded
    elif [ "$?" = 113 ]; then
        echo unloaded
    else
        echo unknown
    fi
}

# Host setup can rewrite and reload the login item before the command switches.
save_login() {
    if [ "$client_only" = yes ]; then return; fi
    [ ! -L "$plist" ] || stop "refusing a linked login item"
    if [ -e "$plist" ]; then
        [ -f "$plist" ] || stop "expected a login item file"
        state=$(login_state)
        [ "$state" != unknown ] || stop "cannot check the hostbox login item"
        cp -p "$plist" "$swap/login"
        saved=$state
    fi
}

restore_login() {
    [ -n "$saved" ] || return 0
    current=$(login_state)
    if cmp -s "$swap/login" "$plist" && [ "$current" = "$saved" ]; then return 0; fi
    if [ "$current" = loaded ]; then
        launchctl bootout "$domain/hostbox" || return 1
    fi
    cp -p "$swap/login" "$plist" || return 1
    [ "$current" != unknown ] || return 1
    if [ "$saved" = loaded ]; then launchctl bootstrap "$domain" "$plist"; fi
}

discard_client() {
    if [ "$(readlink "$link" 2>/dev/null)" = "$opt/venv/bin/hostbox" ]; then
        if [ -n "$previous" ]; then mv -f "$swap/old" "$link" || :
        else rm -f "$link"; fi
    fi
    if ! restore_login; then
        echo "hostbox: could not restore login item, keeping $swap/login and $opt" >&2
        return 0
    fi
    if [ "$(readlink "$link" 2>/dev/null)" != "$opt/venv/bin/hostbox" ]; then
        rm -rf "$opt"
    fi
    if [ -n "${swap:-}" ]; then rm -rf "$swap"; fi
}

activate_client() {
    [ -x "$opt/venv/bin/hostbox" ] || stop "missing client command"
    mv -f "$swap/new" "$link"
    trap 'rm -rf "$work"' EXIT
    rm -rf "$swap" || echo "hostbox: could not clean up $swap" >&2
    # A stopped job still names its interpreter on disk. A loaded one may
    # outlive its plist. Only prune when both are known to be absent.
    if [ -n "$previous" ] && [ ! -e "$plist" ] && [ ! -L "$plist" ] &&
       [ "$(login_state)" = unloaded ]; then
        rm -rf "$old" || echo "hostbox: could not remove $old" >&2
    fi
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
prepare_client
tar --no-same-owner --no-same-permissions -xzf "$client" -C "$opt" --strip-components=1
"$opt/python/bin/python3" -m venv --without-pip "$opt/venv"
"$opt/python/bin/python3" -m pip --python "$opt/venv/bin/python" install --quiet \
    --no-index --find-links "$opt/wheels" hostbox
save_login
"$then" host install --from "$tarball" --sha256 "$digest" "$@"
activate_client
echo "hostbox: the client is $HOME/.local/bin/hostbox$path" >&2
}

main "$@"
