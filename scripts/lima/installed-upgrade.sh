#!/bin/sh
# Runs scripts/installed-upgrade.sh on a Lima VM with nested KVM: builds the release at
# REF (default HEAD) and this checkout's, one version later, then an upgrade pass and a
# rollback pass, each on a fresh boot, since Apple's hypervisor ends the VM on the 60th
# microVM since its kernel booted, and each purges after, on a fresh boot if it must.
# usage: HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH scripts/lima/installed-upgrade.sh VM [REF]
#    or: HOSTBOX_UPGRADE_RUNTIME=docker scripts/lima/installed-upgrade.sh VM [REF]
set -eu

vm=$1
ref=${2:-HEAD}
runtime=${HOSTBOX_UPGRADE_RUNTIME:-firecracker}
dir=hostbox-upgrade
in_vm() {
    echo "== $*"
    limactl shell "$vm" bash -lc "cd ~/$dir/next && HOSTBOX_UPGRADE_RUNTIME=$runtime $*"
}
reboot() {
    echo "== reboot $vm"
    limactl stop "$vm" || limactl stop -f "$vm"
    limactl start "$vm"
}

limactl start "$vm" >/dev/null 2>&1 || true
limactl shell "$vm" bash -c "sudo rm -rf ~/$dir && mkdir -p ~/$dir/old ~/$dir/next"
git archive "$ref" | limactl shell "$vm" tar -xf - -C "$dir/old"
git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf - -T - |
    limactl shell "$vm" tar -xzf - -C "$dir/next"
if [ "$runtime" = docker ]; then
    in_vm scripts/installed-upgrade.sh build
else
    for file in "$HOSTBOX_KERNEL" "$HOSTBOX_AGENT"; do
        limactl copy "$file" "$vm:$dir/"
    done
    kernel=\$HOME/$dir/$(basename "$HOSTBOX_KERNEL")
    agent=\$HOME/$dir/$(basename "$HOSTBOX_AGENT")
    in_vm "HOSTBOX_KERNEL=$kernel HOSTBOX_AGENT=$agent scripts/installed-upgrade.sh build"
fi

status=0
for pass in upgrade rollback; do
    reboot
    in_vm scripts/installed-upgrade.sh "$pass" || status=1
    if ! in_vm scripts/installed-upgrade.sh purge; then
        status=1
        reboot
        in_vm scripts/installed-upgrade.sh purge
    fi
done
exit "$status"
