#!/bin/sh
# Builds out/release: a tarball with Python, uv, the wheels, and the base image,
# SHA256SUMS, and an install.sh that pins it. Run it on the target's arch.
# --clients adds the Mac client tarballs: uv, Python, and the wheels.
set -eu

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
printf '{"version": "%s", "templates": {"base": {"version": "%s", "file": "templates/base.tar", "sha256": "%s"}}}\n' \
    "$version" "$image" "$sum" >"$stage/manifest.json"

tar -czf "$out/$name.tar.gz" -C "$out" "$name"

clients=
[ "${1:-}" != --clients ] || clients="arm64 amd64"
for client in $clients; do
    case $client in
        arm64) machine=aarch64 wheel_arch=arm64 sha256=d75e3d2bfc203d17388edaabd3aa37958edbcbfc36219e3ee0d31bb080b4baa2 ;;
        amd64) machine=x86_64 wheel_arch=x86_64 sha256=f1b919f740bd6be1d014ff58c4271b0779a32198adfb19ad9c5d1c4d9b2b4301 ;;
    esac
    folder=hostbox-$version-client-darwin-$client
    mkdir -p "$out/$folder/wheels"
    fetch_uv "$machine-apple-darwin" "$sha256" "$out/download/$client"
    cp "$out/download/$client/uv" "$out/$folder/uv"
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
