set -e
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y -qq docker.io make git xfsprogs nftables build-essential flex bison bc libelf-dev libssl-dev e2fsprogs jq curl rsync python3 >/dev/null
sudo usermod -aG docker,kvm $USER
curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1
V=v1.17.0
A=$(uname -m)
curl -fsSL https://github.com/firecracker-microvm/firecracker/releases/download/$V/firecracker-$V-$A.tgz | tar -xz -C /tmp
sudo install /tmp/release-$V-$A/firecracker-$V-$A /usr/local/bin/firecracker
sudo install /tmp/release-$V-$A/jailer-$V-$A /usr/local/bin/jailer
G=go1.26.2
curl -fsSL https://go.dev/dl/$G.linux-arm64.tar.gz | sudo tar -C /usr/local -xz
sudo ln -sf /usr/local/go/bin/go /usr/local/bin/go
firecracker --version | head -1
/usr/local/bin/go version
