#!/bin/sh
# Writes SHA256SUMS for every hostbox-* file in a release folder and the Lima archive that
# hostbox/host/opt.py pins, and install.sh with the
# version and the SHA-256 of SHA256SUMS stamped in. With HOSTBOX_RELEASE_KEY naming an SSH
# private key, it signs SHA256SUMS into SHA256SUMS.sig, for hostbox host upgrade to check.
set -eu

out=$1
version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
# Only the draft combines both platform builds and both guest jobs.
check_final() (
    kernel=$(sed -n 's/^KERNEL_VERSION=//p' templates/kernel/pin)
    [ -n "$version" ] && [ -n "$kernel" ] || exit 1
    cd "$out" || exit 1
    for arch in amd64 arm64; do
        linux=hostbox-$version-linux-$arch
        for file in "$linux.tar.gz" "$linux-vmlinux-$kernel" "$linux-base.ext4" \
                    "hostbox-$version-client-darwin-$arch.tar.gz"; do
            [ -f "$file" ] && [ ! -L "$file" ] && [ -s "$file" ] || exit 1
        done
    done
    set -- *
    [ "$#" = 8 ] || exit 1
    for file in .[!.]* ..?*; do
        if [ -e "$file" ] || [ -L "$file" ]; then exit 1; fi
    done
)
if [ "${2:-}" = --final ]; then
    check_final || { echo "release: expected exactly eight release payloads" >&2; exit 1; }
fi
pinned() {
    awk -v field="$1" -v pattern="$2" '
        $0 ~ ("^[[:space:]]*" field "[[:space:]]*=") {
            count++
            if ($0 ~ ("^" field " = \"" pattern "\"$")) value = substr($3, 2, length($3)-2)
        }
        END {
            if (count != 1 || !length(value)) exit 1
            print value
        }
    ' hostbox/host/opt.py || { echo "release: missing or invalid Lima $1" >&2; exit 1; }
}
lima=$(pinned VERSION '[0-9]+[.][0-9]+[.][0-9]+')
digest=$(pinned SHA256 '[0-9a-f]+')
[ "${#digest}" -eq 64 ] || { echo "release: invalid Lima SHA256 length" >&2; exit 1; }
(cd "$out" && sha256sum -- hostbox-* >SHA256SUMS)
echo "$digest  lima-$lima-Darwin-arm64.tar.gz" >>"$out/SHA256SUMS"
rm -f "$out/SHA256SUMS.sig"
if [ -n "${HOSTBOX_RELEASE_KEY:-}" ]; then
    ssh-keygen -q -Y sign -f "$HOSTBOX_RELEASE_KEY" -n hostbox-release "$out/SHA256SUMS"
else
    echo "release: SHA256SUMS is not signed; HOSTBOX_RELEASE_KEY names the key that signs it" >&2
fi
sum=$(sha256sum "$out/SHA256SUMS" | cut -d' ' -f1)
sed "s/@VERSION@/$version/;s/@SHA256@/$sum/" install.sh >"$out/install.sh"
