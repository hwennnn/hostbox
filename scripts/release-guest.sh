#!/bin/sh
# Copies each arch's guest kernel and base.ext4, from $1/guest-<arch>/, into the release $2.
set -eu

version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
for arch in amd64 arm64; do
    from=$1/guest-$arch
    kernel=$(cd "$from/kernel" && echo vmlinux-*[0-9])
    cp "$from/kernel/$kernel" "$2/hostbox-$version-linux-$arch-$kernel"
    cp "$from/base.ext4" "$2/hostbox-$version-linux-$arch-base.ext4"
done
