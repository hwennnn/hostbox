#!/bin/sh
# Builds out/release: a tarball with Python, uv, the wheels, the base image, and the
# sources of the templates built on it, SHA256SUMS, and an install.sh that pins it. Run it on the target's arch.
# HOSTBOX_KERNEL and HOSTBOX_AGENT, naming the guest kernel and hostbox-agent, add
# Firecracker: the pinned firecracker and jailer, the kernel, base.ext4, agent, tools.
# --clients adds the Mac client tarballs: Python and the wheels, which install.sh puts in
# a venv with Python's own pip.
# It refuses a Debian snapshot pin older than scripts/snapshot-pin.sh allows, and builds
# git archive of HEAD, or with HOSTBOX_RELEASE_TREE=1 this folder as it is.
set -eu

if ! sh "$(dirname "$0")/snapshot-pin.sh" check >/dev/null; then
    if [ -z "${HOSTBOX_OLD_SNAPSHOT:-}" ]; then
        cat >&2 <<'SAID'
release: refused. Two ways on:
  1. Build this commit on the pin it has, without those fixes:
       HOSTBOX_OLD_SNAPSHOT=1 make release
  2. Move the pin, and commit it, since a release holds only what a commit holds:
       scripts/snapshot-pin.sh bump
       git commit -m "build: move the Debian pin" templates/base/snapshot.sh
       make release
SAID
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

root=$(pwd -P)
out=$root/out/release
# What the build records, for the next one to remove what a killed one left: beside the
# release, as an installed hostbox's data belongs to root.
export HOSTBOX_DATA_DIR="${HOSTBOX_DATA_DIR:-$root/out/data}"
epoch=$(date +%s)
if [ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$root" ]; then
    commit=$(git rev-parse HEAD)
    changed=$(git status --porcelain)
else
    commit=none changed="this folder is not a checkout of hostbox"
fi
if [ -n "$changed" ] && [ -z "${HOSTBOX_RELEASE_TREE:-}" ]; then
    echo "release: refused, since a release holds only what a commit holds:" >&2
    echo "$changed" | head -n 10 >&2
    echo "release: commit or remove those, or HOSTBOX_RELEASE_TREE=1 builds this folder as it is" >&2
    exit 1
fi
rm -rf "$out"
mkdir -p "$out/src" "$out/download"
if [ -z "$changed" ]; then
    echo "release: building commit $commit" >&2
    git archive -o "$out/src.tar" HEAD
    epoch=$(git log -1 --format=%ct HEAD)
else
    echo "release: building the files in this folder as they are, since HOSTBOX_RELEASE_TREE is set" >&2
    [ "$commit" = none ] || commit=$commit-dirty
    tar -cf "$out/src.tar" --exclude=./out --exclude=./.venv --exclude=./.git \
        --exclude=__pycache__ --exclude='._*' .
fi
tar -xf "$out/src.tar" -C "$out/src" && rm "$out/src.tar"
[ -z "${HOSTBOX_KERNEL:-}" ] || HOSTBOX_KERNEL=$(readlink -f "$HOSTBOX_KERNEL")
[ -z "${HOSTBOX_AGENT:-}" ] || HOSTBOX_AGENT=$(readlink -f "$HOSTBOX_AGENT")
[ -z "${HOSTBOX_RELEASE_KEY:-}" ] || HOSTBOX_RELEASE_KEY=$(readlink -f "$HOSTBOX_RELEASE_KEY")
cd "$out/src"

snapshot=$(sh "$(dirname "$0")/snapshot-pin.sh" day)
version=$(sed -n 's/^version = "\(.*\)"/\1/p' pyproject.toml)
arch=$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')
name=hostbox-$version-linux-$arch
stage=$out/$name
mkdir -p "$stage/wheels" "$stage/templates"
# Each tarball sorted, with no owner, and no time later than the commit's.
pack() {
    tar --sort=name --mtime=@"$epoch" --clamp-mtime --owner=0 --group=0 --numeric-owner \
        -cf "$out/$1.tar" -C "$out" "$1"
    gzip -n "$out/$1.tar"
}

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
SOURCE_DATE_EPOCH=$epoch "$uv" build --quiet --wheel --out-dir "$stage/wheels"
"$uv" export --quiet --frozen --no-dev --no-emit-project \
    --format requirements-txt -o "$out/requirements.txt"
"$stage/python/bin/python3" -B -m pip wheel --quiet --no-deps --require-hashes \
    --only-binary :all: -r "$out/requirements.txt" --wheel-dir "$stage/wheels"
cp "$uv" "$stage/uv"

agent=${HOSTBOX_KERNEL:+${HOSTBOX_AGENT:-}}
image=$("$uv" run --frozen python -m hostbox.cli.release "$stage/templates" ${agent:+"$agent"})
sum=$(sha256sum "$stage/templates/base.tar" | cut -d' ' -f1)
proxy=$("$uv" run --frozen python -c 'from hostbox.egress.docker import tag; print(tag())')

entry() {
    printf '"%s": {"file": "%s", "sha256": "%s"}' "$1" "$2" "$(sha256sum "$stage/$2" | cut -d' ' -f1)"
}
# The sources of the templates an install builds on its base, one tar each, the same
# bytes from the same files.
mkdir -p "$stage/templates/source"
sources=
templates=$("$uv" run --frozen python -c 'from hostbox.domain.types import SOURCES; print(*SOURCES)')
[ "$templates" = "dev desktop agent" ] || {
    echo "release: expected dev desktop agent, got '$templates'" >&2
    exit 1
}
for template in $templates; do
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
        -cf "$stage/templates/source/$template.tar" -C templates "$template"
    sources="$sources${sources:+, }$(entry "$template" "templates/source/$template.tar")"
done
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
    install -m 755 "$HOSTBOX_AGENT" "$stage/templates/hostbox-agent"
    tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner \
        -cf "$stage/templates/source/export.tar" -C templates export base/snapshot.sh
    vm=", \"vm\": {$(entry firecracker bin/firecracker), $(entry jailer bin/jailer), $(entry kernel "templates/$kernel"), $(entry rootfs templates/base.ext4), $(entry agent templates/hostbox-agent), $(entry tools templates/source/export.tar)}"
else
    echo "release: no Firecracker; HOSTBOX_KERNEL and HOSTBOX_AGENT name the guest kernel and hostbox-agent" >&2
fi
printf '{"version": "%s", "commit": "%s", "debianSnapshot": "%s", "templates": {"base": {"version": "%s", "file": "templates/base.tar", "sha256": "%s"}}, "egress": {"file": "templates/egress.tar", "sha256": "%s", "tag": "%s"}, "sources": {%s}%s}\n' \
    "$version" "$commit" "$snapshot" "$image" "$sum" "$(sha256sum "$stage/templates/egress.tar" | cut -d' ' -f1)" "$proxy" "$sources" "$vm" >"$stage/manifest.json"

pack "$name"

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
    pack "$folder"
    rm -rf "${out:?}/$folder"
done
rm -rf "$stage"

scripts/release-sums.sh "$out"
rm -rf "$stage" "$out/python" "$out/download" "$out/requirements.txt" "$out/src"
echo "$out/$name.tar.gz"
