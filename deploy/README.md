# Runbook: a Linux host

This page is for repair: what each installed file is and how to check it. For everyday commands, see [run a host](../docs/how-to/run-a-host.md).

`hostbox host install` lays these six files down ([hosts](../docs/spec/hosts.md#what-the-installer-generates)), and `hostbox host status` says what it found. `render_units` in [`hostbox/host/units.py`](../hostbox/host/units.py) writes all but the last from the host's plan. Change them there, and never by hand on a host.

| File | What it is |
|---|---|
| `/etc/hostbox/config.toml` | The runtime, the slice and the disk pool for Docker guests, the pool, and the limits |
| `/etc/systemd/system/hostboxd.service` | The daemon. It loads the firewall, then starts `hostbox up`, which reads the config |
| `/etc/systemd/system/hostbox.slice` | The memory and CPU caps over all guests |
| `/etc/hostbox/firewall.nft` | The `nftables` table `hostbox` |
| `/etc/sysctl.d/90-hostbox.conf` | The low dirty limits, host-wide, or no setting where they are off |
| `/etc/systemd/system/hostbox-pool.service` | The disk pool's mount, made only where the installer made the pool. `hostbox.host.disk` renders it |

## Before the first start

For a limit on each disk, `/var/lib/hostbox` must be its own XFS filesystem, mounted `prjquota,nosuid,nodev`. Where nothing is mounted there and the folder is absent or empty, the installer makes one: `/var/lib/hostbox-pool.img`, mounted by `hostbox-pool.service`. Where the owner mounted something else there first, the install works, writes no `disk_pool`, and says disks are not limited. The options belong on the filesystem's own mount, because a bind volume drops them. On a loop file, attach it with `losetup --direct-io=on`, or every write is cached twice and charged twice.

```sh
findmnt -no FSTYPE,OPTIONS /var/lib/hostbox
```

It prints `xfs` and options that include `nosuid,nodev` and `prjquota`.

## Apply and check

```sh
sudo sysctl -p /etc/sysctl.d/90-hostbox.conf
sudo systemctl daemon-reload
sudo systemctl enable --now hostboxd
systemctl is-active hostboxd hostbox.slice
cat /sys/fs/cgroup/hostbox.slice/memory.max /sys/fs/cgroup/hostbox.slice/cpuset.cpus.effective
sudo nft list table inet hostbox
```

`memory.max` is `MemoryMax` in bytes. `cpuset.cpus.effective` is `AllowedCPUs`, every CPU but the last.

On Docker, check that guests are inside the slice once a machine runs. Confirm Docker uses this host’s engine and set `machine_id` to the full ID of that running machine on this host.

```sh
systemd-cgls --no-pager /hostbox.slice
docker inspect --format '{{.HostConfig.CgroupParent}}' "hostbox-${machine_id:?set the verified machine ID first}"
```

The first lists a scope for each machine, and the second prints `hostbox.slice`.

## When something is wrong

[Find the symptom and repair the install](../docs/how-to/troubleshoot.md).
