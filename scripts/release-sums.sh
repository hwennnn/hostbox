#!/bin/sh
# Writes SHA256SUMS for every hostbox-* file in a release folder, and install.sh with the
# version and the SHA-256 of SHA256SUMS stamped in.
set -eu

out=$1
version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
(cd "$out" && sha256sum -- hostbox-* >SHA256SUMS)
sum=$(sha256sum "$out/SHA256SUMS" | cut -d' ' -f1)
sed "s/@VERSION@/$version/;s/@SHA256@/$sum/" install.sh >"$out/install.sh"
