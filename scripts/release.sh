#!/bin/sh
# Builds out/release: a tarball with Python, uv, the wheels, and the base image,
# SHA256SUMS, and an install.sh that pins it. Run it on the target's arch.
# HOSTBOX_KERNEL and HOSTBOX_AGENT, naming the guest kernel and hostbox-agent, add
# Firecracker: the pinned firecracker and jailer, the kernel, and base.ext4.
# --clients adds the Mac client tarballs: Python and the wheels, which install.sh puts in
# a venv with Python's own pip.
# It refuses a Debian snapshot pin older than scripts/snapshot-pin.sh allows.
set -eu

if ! sh "$(dirname "$0")/snapshot-pin.sh" check >/dev/null; then
    if [ -z "${HOSTBOX_OLD_SNAPSHOT:-}" ]; then
        echo "release: refused; HOSTBOX_OLD_SNAPSHOT=1 rebuilds an old release on its own pin" >&2
        exit 1
    fi
    echo "release: building on it anyway, since HOSTBOX_OLD_SNAPSHOT is set" >&2
fi

uv_version=0.11.33
case "$(uname -m)" in
    x86_64) uv_sha256=aa9fca823c03289fb6e3460b3dc864f3ea895cafaf9b99247701a67b17d1b018 ;;
    aarch64) uv_sha256=9ed88a9a42de3102f9704d021ab186fdf8a69a7ad9a1d3f3486ac6b1e55d6141 ;;
    *)
        echo "release: $(uname -m) is not x86_64 or aarch64" >&2
        exit 1
        ;;
esac

version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
arch=$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')
name=hostbox-$version-linux-$arch
out=out/release
stage=$out/$name

rm -rf "$out"
mkdir -p "$stage/wheels" "$stage/templates" "$out/download"

fetch_uv() {
    file=uv-$1.tar.gz
    curl -fsSL --retry 3 -o "$out/download/$file" \
        "https://github.com/astral-sh/uv/releases/download/$uv_version/$file"
    echo "$2  $out/download/$file" | sha256sum --check --quiet -
    mkdir -p "$3"
    tar -xzf "$out/download/$file" -C "$3" --strip-components=1
}
fetch_uv "$(uname -m)-unknown-linux-gnu" "$uv_sha256" "$out/download"
uv=$out/download/uv

"$uv" python install --quiet --no-bin --install-dir "$out/python" 3.13
mv "$(find "$out/python" -mindepth 1 -maxdepth 1 -type d -name 'cpython-3.13*' | head -n 1)" \
    "$stage/python"
"$uv" build --quiet --wheel --out-dir "$stage/wheels"
"$uv" export --quiet --frozen --no-dev --no-emit-project \
    --format requirements-txt -o "$out/requirements.txt"
"$stage/python/bin/python3" -B -m pip wheel --quiet --no-deps --require-hashes \
    --only-binary :all: -r "$out/requirements.txt" --wheel-dir "$stage/wheels"
cp "$uv" "$stage/uv"

"$uv" run --frozen hostbox template build base >/dev/null
docker save hostbox-template-base:latest -o "$stage/templates/base.tar"
image=$(docker image inspect --format '{{.Id}}' hostbox-template-base:latest)
image=$(echo "${image#sha256:}" | cut -c1-12)
sum=$(sha256sum "$stage/templates/base.tar" | cut -d' ' -f1)

entry() {
    printf '"%s": {"file": "%s", "sha256": "%s"}' "$1" "$2" "$(sha256sum "$stage/$2" | cut -d' ' -f1)"
}
vm=
if [ -n "${HOSTBOX_KERNEL:-}" ] && [ -n "${HOSTBOX_AGENT:-}" ]; then
    pin() { sed -n "s/^$1=//p" "templates/$2/pin"; }
    fc_version=$(pin FIRECRACKER_VERSION firecracker)
    fc_sha256=$(pin "FIRECRACKER_SHA256_$(uname -m)" firecracker)
    kernel=vmlinux-$(pin KERNEL_VERSION kernel)
    fc=firecracker-$fc_version-$(uname -m)
    curl -fsSL --retry 3 -o "$out/download/$fc.tgz" \
        "https://github.com/firecracker-microvm/firecracker/releases/download/$fc_version/$fc.tgz"
    echo "$fc_sha256  $out/download/$fc.tgz" | sha256sum --check --quiet -
    tar -xzf "$out/download/$fc.tgz" -C "$out/download"
    unpacked=$out/download/release-$fc_version-$(uname -m)
    mkdir -p "$stage/bin"
    install -m 755 "$unpacked/$fc" "$stage/bin/firecracker"
    install -m 755 "$unpacked/jailer-$fc_version-$(uname -m)" "$stage/bin/jailer"
    install -m 644 "$HOSTBOX_KERNEL" "$stage/templates/$kernel"
    "$uv" run --frozen hostbox template export base --agent "$HOSTBOX_AGENT" \
        -o "$stage/templates/base.ext4"
    vm=", \"vm\": {$(entry firecracker bin/firecracker), $(entry jailer bin/jailer), $(entry kernel "templates/$kernel"), $(entry rootfs templates/base.ext4)}"
else
    echo "release: no Firecracker; HOSTBOX_KERNEL and HOSTBOX_AGENT name the guest kernel and hostbox-agent" >&2
fi
printf '{"version": "%s", "templates": {"base": {"version": "%s", "file": "templates/base.tar", "sha256": "%s"}}%s}\n' \
    "$version" "$image" "$sum" "$vm" >"$stage/manifest.json"

tar -czf "$out/$name.tar.gz" -C "$out" "$name"

clients=
[ "${1:-}" != --clients ] || clients="arm64 amd64"
for client in $clients; do
    case $client in
        arm64) machine=aarch64 wheel_arch=arm64 ;;
        amd64) machine=x86_64 wheel_arch=x86_64 ;;
    esac
    folder=hostbox-$version-client-darwin-$client
    mkdir -p "$out/$folder/wheels"
    "$uv" python install --quiet --no-bin --install-dir "$out/python" "cpython-3.13-macos-$machine-none"
    mv "$(find "$out/python" -mindepth 1 -maxdepth 1 -type d -name "cpython-3.13*-macos-$machine-none" | head -n 1)" \
        "$out/$folder/python"
    cp "$stage"/wheels/hostbox-*.whl "$out/$folder/wheels"
    "$stage/python/bin/python3" -B -m pip download --quiet --disable-pip-version-check --no-deps \
        --require-hashes --only-binary :all: --platform "macosx_11_0_$wheel_arch" \
        --python-version 3.13 --implementation cp --abi cp313 \
        -r "$out/requirements.txt" --dest "$out/$folder/wheels"
    tar -czf "$out/$folder.tar.gz" -C "$out" "$folder"
    rm -rf "${out:?}/$folder"
done
rm -rf "$stage"

scripts/release-sums.sh "$out"
rm -rf "$stage" "$out/python" "$out/download" "$out/requirements.txt"
echo "$out/$name.tar.gz"
