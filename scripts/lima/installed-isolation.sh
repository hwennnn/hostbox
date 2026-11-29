#!/bin/sh
# Runs scripts/installed-isolation.sh on a Lima VM with nested KVM: install from an
# ext4 host, the suite, on Docker hostbox doctor --isolation, a restart of hostboxd, on
# Docker three restarts of the proxy by the engine, a reboot, then booted and row 4
# again, then purge. Apple's hypervisor stops the VM at its 60th microVM since boot, so
# on Firecracker the suite runs in four parts of fewer than 40 microVMs, each from a
# fresh boot.
# usage: HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH scripts/lima/installed-isolation.sh VM
#    or: HOSTBOX_ISOLATION_RUNTIME=docker scripts/lima/installed-isolation.sh VM
# HOSTBOX_ISOLATION_STRICT=1 fails the run on a row or a control not shown.
set -eu

vm=$1
runtime=${HOSTBOX_ISOLATION_RUNTIME:-firecracker}
dir=hostbox-isolation
in_vm() {
    echo "== $*"
    limactl shell "$vm" bash -lc "cd ~/$dir && HOSTBOX_ISOLATION_RUNTIME=$runtime \
HOSTBOX_ISOLATION_STRICT=${HOSTBOX_ISOLATION_STRICT:-} $*"
}

limactl start "$vm" >/dev/null 2>&1 || true
git ls-files -co --exclude-standard | COPYFILE_DISABLE=1 tar --no-xattrs -czf - -T - |
    limactl shell "$vm" bash -c "sudo rm -rf ~/$dir && mkdir -p ~/$dir/out && tar -xzf - -C ~/$dir"
vm_files=
if [ "$runtime" = firecracker ]; then
    for file in "$HOSTBOX_KERNEL" "$HOSTBOX_AGENT"; do
        limactl copy "$file" "$vm:$dir/out/"
    done
    vm_files="HOSTBOX_KERNEL=out/$(basename "$HOSTBOX_KERNEL") \
HOSTBOX_AGENT=out/$(basename "$HOSTBOX_AGENT")"
fi

# A failed install or boot check still purges, so the next run starts clean.
if ! in_vm "$vm_files scripts/installed-isolation.sh install" ||
    ! in_vm scripts/installed-isolation.sh booted; then
    in_vm scripts/installed-isolation.sh purge || true
    exit 1
fi
reboot() {
    echo "== reboot $vm"
    limactl stop "$vm" || limactl stop -f "$vm"
    limactl start "$vm"
}
status=0
if [ "$runtime" = docker ]; then
    in_vm scripts/installed-isolation.sh suite || status=1
    in_vm scripts/installed-isolation.sh doctor || status=1
else
    a="fork_bomb or memory_flood or tmpfs_fill or disk_fill"
    b="inode or init_output or cpu_spin"
    c="io_ or metadata or reach or host_port"
    for part in "$a" "$b" "$c" "not ($a or $b or $c)"; do
        reboot
        in_vm scripts/installed-isolation.sh booted || status=1
        in_vm scripts/installed-isolation.sh suite -k "'$part'" || status=1
    done
fi
in_vm scripts/installed-isolation.sh restart || status=1
[ "$runtime" != docker ] || in_vm scripts/installed-isolation.sh proxy-restart || status=1
reboot
in_vm scripts/installed-isolation.sh booted || status=1
in_vm scripts/installed-isolation.sh suite -k disk_fill_is_contained || status=1
in_vm scripts/installed-isolation.sh purge || status=1
exit "$status"
