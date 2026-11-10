#!/bin/sh
# Runs scripts/installed-isolation.sh on a Lima VM with nested KVM: install from an
# ext4 host, the suite, a restart of hostboxd, a reboot, then booted and row 4 again,
# then purge.
# usage: HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH scripts/lima/installed-isolation.sh VM
set -eu

vm=$1
dir=hostbox-isolation
in_vm() {
    echo "== $*"
    limactl shell "$vm" bash -lc "cd ~/$dir && $*"
}

limactl start "$vm" >/dev/null 2>&1 || true
git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf - -T - |
    limactl shell "$vm" bash -c "sudo rm -rf ~/$dir && mkdir -p ~/$dir/out && tar -xzf - -C ~/$dir"
for file in "$HOSTBOX_KERNEL" "$HOSTBOX_AGENT"; do
    limactl copy "$file" "$vm:$dir/out/"
done
kernel=out/$(basename "$HOSTBOX_KERNEL")
agent=out/$(basename "$HOSTBOX_AGENT")

# A failed install or boot check still purges, so the next run starts clean.
if ! in_vm "HOSTBOX_KERNEL=$kernel HOSTBOX_AGENT=$agent scripts/installed-isolation.sh install" ||
    ! in_vm scripts/installed-isolation.sh booted; then
    in_vm scripts/installed-isolation.sh purge || true
    exit 1
fi
status=0
in_vm scripts/installed-isolation.sh suite || status=1
in_vm scripts/installed-isolation.sh restart || status=1
echo "== reboot $vm"
limactl stop "$vm" || limactl stop -f "$vm"
limactl start "$vm"
in_vm scripts/installed-isolation.sh booted || status=1
in_vm scripts/installed-isolation.sh suite -k disk_fill_is_contained || status=1
in_vm scripts/installed-isolation.sh purge || status=1
exit "$status"
