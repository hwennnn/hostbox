# Troubleshoot a Linux install

If a client command failed, run `hostbox hosts ls` on the client. Check the saved name and address, then replace `NAME` below with that name.

```sh
hostbox ls --host NAME
```

An empty list with exit status 0 means the server answered. An agent might see no machines even when the owner sees several. If the name is missing or the address is wrong, [check pairing](/hostbox/setup/#4-connect-the-agents-computer) before changing the server.

On the Linux host, inspect the systemd service and recent log entries.

```sh
sudo systemctl status hostboxd --no-pager
sudo journalctl -u hostboxd -n 50 --no-pager
```

Look for `active (running)`. If the service is up, [check host health and capacity](/hostbox/how-to/run-a-host/#look-first). Match the symptom below, then retry the failed check. Replace `RELEASE` with a verified release tarball. Ask the owner before restarting services or granting access.

| You see | It means | Do this |
|---|---|---|
| `hostboxd` is `activating`, and the journal names `nft` | The table did not load, so `hostboxd` refuses to start and no guest runs unguarded | `sudo nft -c -f /etc/hostbox/firewall.nft` prints the bad line |
| `nft list table inet hostbox` says no such table | Something flushed it. Debian's `/etc/nftables.conf` starts with `flush ruleset`, so a restart of `nftables.service` does this | `sudo systemctl restart hostboxd`. Instances keep running, and the table is back |
| A guest is not under `hostbox.slice`, and `HostConfig.CgroupParent` is empty | `cgroup_parent` is missing from the config, or the guest was made before it was set | Restore the installer’s `cgroup_parent` setting, run `sudo systemctl restart hostboxd`, then stop and start the machine |
| The client cannot verify the local daemon or read its token | Check the service and clear inherited overrides. The Linux `hostbox` group can read the owner token but cannot traverse the private run directory or verify the PID lock | Use the administrator's own account for local pairing. For a separate login, [use SSH or an existing trusted HTTPS endpoint](/hostbox/setup/#4-connect-the-agents-computer). Keep the directory and token permissions intact |
| An older detached daemon is running but local verification fails | Older versions could write `hostboxd.url` before the final process claimed `hostboxd.pid`. The client rejects a URL file older than the PID file | Ask the administrator to plan a restart with the updated daemon during the next maintenance window. Leave shared workloads running and keep the files intact |
| `hostboxd` is `activating`, and the journal says `/etc/hostbox/token is missing` | `/etc/hostbox` is read-only to `hostboxd`, so only the installer makes the token | `sudo hostbox host install --from RELEASE`, with a signed tarball, or follow [Setup](/hostbox/setup/) to reinstall. Every client pairs again, because the token is new |
| `hostbox down` says `no access to /run/hostbox/hostboxd.pid` | Stopping `hostboxd` takes root, even for the `hostbox` group | `sudo hostbox down`. This stops all machines. The daemon stays down until the next boot or `sudo systemctl start hostboxd` |
| A create fails with `xfs_quota: cannot setup path` or `cannot set limits` | The config has `disk_pool`, and `/var/lib/hostbox` is no longer XFS mounted with `prjquota`. The disk is refused, because it would have no limit | Mount it as [Before the first start](https://github.com/hwennnn/hostbox/blob/main/deploy/README.md#before-the-first-start) says, or run the installer again to go without the limit |
| `hostboxd` fails with status 226 | A path in `ReadWritePaths` is missing | `sudo mkdir -p /var/lib/hostbox` |
| A guest's cgroup lost its limits on Firecracker | `systemctl set-property` on the slice clears `cgroup.subtree_control` | `sudo systemctl restart hostboxd`, which writes it again |
| The dirty limits are still set after an uninstall | Removing the file does not put the old values back | They return at the next reboot |

See [the installed files](https://github.com/hwennnn/hostbox/blob/main/deploy/README.md) for checks on the mount, service and firewall. The contract describes [startup and recovery](/hostbox/spec/ops/#crash-recovery) and [what the installer generates](/hostbox/spec/hosts/#what-the-installer-generates).
