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

main() {
# preflight: nothing above the end of this block changes the machine
[ "${1:-}" = --from ] && [ -n "${2:-}" ] ||
    stop "no download address yet: sudo sh install.sh --from hostbox-$VERSION-linux-<arch>.tar.gz"
[ -f "$2" ] || stop "no release at $2"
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
tarball=$2
sums=$(dirname "$2")/SHA256SUMS
[ -f "$sums" ] || stop "no SHA256SUMS beside $2"
shift 2
# preflight: end

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
echo "$SHA256  $sums" | sha256sum --check --quiet -
digest=$(awk -v name="$(basename "$tarball")" \
    '$2 == name { print $1; found = 1 } END { exit !found }' "$sums")
echo "$digest  $tarball" | sha256sum --check --quiet -
umask 022
tar --no-same-owner --no-same-permissions -xzf "$tarball" -C "$work" --strip-components=1
"$work/uv" venv --quiet --python "$work/python/bin/python3" "$work/venv"
"$work/uv" pip install --quiet --python "$work/venv/bin/python" --no-index \
    --find-links "$work/wheels" hostbox
"$work/venv/bin/hostbox" host install --from "$tarball" --sha256 "$digest" "$@"
}

main "$@"
