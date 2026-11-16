#!/bin/sh
# Writes SHA256SUMS for every hostbox-* file in a release folder and the Lima archive that
# hostbox/host/opt.py pins, and install.sh with the
# version and the SHA-256 of SHA256SUMS stamped in. With HOSTBOX_RELEASE_KEY naming an SSH
# private key, it signs SHA256SUMS into SHA256SUMS.sig, for hostbox host upgrade to check.
set -eu

out=$1
version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
(cd "$out" && sha256sum -- hostbox-* >SHA256SUMS)
pinned() { sed -n "s/^$1 = \"\(.*\)\"$/\1/p" hostbox/host/opt.py; }
echo "$(pinned SHA256)  lima-$(pinned VERSION)-Darwin-arm64.tar.gz" >>"$out/SHA256SUMS"
rm -f "$out/SHA256SUMS.sig"
if [ -n "${HOSTBOX_RELEASE_KEY:-}" ]; then
    ssh-keygen -q -Y sign -f "$HOSTBOX_RELEASE_KEY" -n hostbox-release "$out/SHA256SUMS"
else
    echo "release: SHA256SUMS is not signed; HOSTBOX_RELEASE_KEY names the key that signs it" >&2
fi
sum=$(sha256sum "$out/SHA256SUMS" | cut -d' ' -f1)
sed "s/@VERSION@/$version/;s/@SHA256@/$sum/" install.sh >"$out/install.sh"
