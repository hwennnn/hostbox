#!/bin/sh
set -eu
. /src/pin
sh /snapshot.sh
apt-get update -qq
apt-get install -y -qq --no-install-recommends bc bison build-essential ca-certificates curl flex \
    git libelf-dev libssl-dev >/dev/null
arch=$(uname -m)
case $arch in
    x86_64) sum=$CONFIG_SHA256_x86_64 target=vmlinux image=vmlinux ;;
    aarch64) sum=$CONFIG_SHA256_aarch64 target=Image image=arch/arm64/boot/Image ;;
esac
cd /tmp
curl -fsSL -o config "$CONFIG_URL/$arch/vmlinux-$KERNEL_VERSION.config"
echo "$sum  config" | sha256sum -c
git init -q linux
cd linux
git fetch -q --depth 1 https://github.com/amazonlinux/linux "$KERNEL_COMMIT"
git checkout -q FETCH_HEAD
[ "$(make -s kernelversion)" = "$KERNEL_VERSION" ]
cp ../config .config
scripts/kconfig/merge_config.sh -m .config /src/hostbox.config
make olddefconfig
while IFS= read -r line; do
    grep -qxF "$line" .config || { echo "the kernel config lost: $line" >&2; exit 1; }
done </src/hostbox.config
make -j"$(nproc)" "$target"
cp "$image" "/out/vmlinux-$KERNEL_VERSION"
cp .config "/out/vmlinux-$KERNEL_VERSION.config"
