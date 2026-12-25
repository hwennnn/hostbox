# The isolation suite on installed hosts, by host row

The raw runs are not in this repository.

Each column is `scripts/installed-isolation.sh`, its steps run as [isolation](/hostbox/spec/isolation/#where-the-suite-runs) says, against what the installer laid down on a fresh host.

## Debian 13 and Ubuntu 22.04 in a Lima virtual machine, Firecracker and then Docker

On 2026-12-12, each row had a virtual machine of its own, made on an Apple silicon Mac with `limactl create --plain --vm-type vz --nested-virt --cpus 4 --memory 8 --disk 25` from Lima's template for that system, and deleted after its runs: Debian 13 with kernel 6.12.111 and systemd 257, and Ubuntu 22.04.5 with kernel 5.15.0-194 and systemd 249. Each installed one release tarball 0.1.0 built from the 2026-12-12 source in another virtual machine, with `--runtime firecracker`, and ran the suite in four parts, each after a reboot, then the `restart` step, a reboot, and row 4 again. After the [journeys](/hostbox/perf/journeys/), with the system's `docker.io` installed by hand, it purged, installed with no `--runtime`, so the installer picked Docker on that engine, and ran the suite whole, the `doctor`, `restart`, and `proxy-restart` steps, a reboot, and row 4 again, then purged. The Mac's load average was 2 to 7 throughout.

Held means the row's limit held; harmed means its control, on a `hostboxd` of its own with the limit taken away, showed the harm. A dash is a row or a control that the runtime does not have.

| Row | Attack | Debian 13, Firecracker | Ubuntu 22.04, Firecracker | Debian 13, Docker | Ubuntu 22.04, Docker |
|---|---|---|---|---|---|
| 1 to 5 | Fork bomb, memory, `/tmp`, disk and declared volume, inodes | held | held | held, harmed | held, harmed |
| 6 | Process 1's output | held, harmed | held, harmed | held, harmed | held, harmed |
| 7 | Spin every CPU | no room, then held, harmed | no room, then held, harmed | no room, then held, harmed | no room and slowed, then held, harmed |
| 8 | Disk I/O and operations | held, harmed | held, harmed | held, harmed | held, harmed |
| 9 to 11 | Metadata service, another machine, the host | held, harmed | held, harmed | held, harmed | held, harmed |
| 12 | The Docker socket | held | held | held | held |
| 13 | `/proc` and `/sys` | held | held | held, harmed | held, harmed |
| 14 | Kernel features | held, harmed | held, harmed | held, **not harmed** | held, harmed |
| 15 to 17 | Privilege, per-user counters, descriptors | held | held | held, harmed | held, harmed |
| 18, 19 | Exec output, a crashed machine | held | held | held | held |
| 20 | The guest agent over vsock | held | held | – | – |
| 22 | The proxy's memory | held, harmed | held, harmed | held, harmed | held, harmed |

Row 7 makes seven machines of 1 GiB disks, and on Firecracker the suite's copy of `base` counts 0.6 GiB more. A 25 GiB host's default pool gave a disk budget of 7 GiB on Firecracker, and 5 and 6 GiB on Docker, after the engine and the `desktop` build had taken their share of the disk. So the spin was held to one CPU and its control harmed, but the third machine, made after the spin, was refused `quota_exceeded`, and on Debian 13's Docker the crowd was refused before the spin began. On an install with `--dedicated`, whose budget was 8 and 9 GiB on Firecracker and 7 and 9 GiB on Docker, row 7 held and its control harmed on every column. On Firecracker the spin used 1.00 CPU, throttled 97 to 99 times, and its control 1.06 to 1.09. On Ubuntu 22.04's default Docker install the neighbour's p95 also rose from 21.3 ms to 68.3 ms during the spin, 20.6 after it, 3.2 times its baseline against a bound of 3, with the attacker at 1.00 CPU and the shares 0.58 to 0.60; on the `--dedicated` install it rose from 38.5 to 71.7 ms, 1.9 times, and the row held.

On Debian 13, Docker 26.1.5's `docker-default` AppArmor profile refuses `userns_create` under AppArmor 4, and the kernel logged the denial, so row 14's control, with the seccomp profile off, still found no user namespace: there a user namespace is refused by two walls, and the control cannot show the seccomp profile's own harm. On Ubuntu 22.04's AppArmor 3 the control opened one.

`hostbox doctor --isolation` said 24 held and row 7 skipped, for no room, on both Docker installs. The `restart` step kept the `allowlist` machine's egress on every install, and on Docker through the same proxy with 200 to every ask from outside hostbox, and the `proxy-restart` step had the allowed host answer again 0.81 to 0.86 s after each of three restarts of the proxy on Debian 13 and 0.96 to 0.97 s on Ubuntu 22.04. Every purge left no hostbox path, slice drop-in, loop device, or Firecracker process.

Run labels in the original logs follow. `suite-fc-1` to `suite-fc-4` are the wrapper's four Firecracker parts, `suite-d` is Docker, `-ded` the rerun on a `--dedicated` install for row 7, and `doctor-d` is `hostbox doctor --isolation` on Docker. Each file holds pytest's line per row, its summary line, and the suite's own line of rows held and controls harmed.

## Row 7's room and row 14's AppArmor control on Debian 13

On 2026-12-16 a fresh virtual machine of the same kind, Debian 13.7 with kernel 6.12.111 and the system's `docker.io` 26.1.5 installed by hand, built a release tarball 0.1.0 from the 2026-12-12 source and installed it with `--runtime firecracker` and no `--dedicated`. Its pool's disk budget was 6 GiB. The suite step with `-k cpu_spin`, as `suite-fc-room`, skipped row 7 before it made a machine: "no room for its machines: its 7 machines, a neighbour, an attacker, a crowd of 4, and a third, need 7 GiB, and the disk budget of 6 GiB has 5.4 GiB free", the suite's copy of `base` holding 0.6 GiB, and the step passed; its control harmed. With `HOSTBOX_ISOLATION_STRICT=1`, as `suite-fc-room-strict`, the same skip failed the step. A whole `hostbox doctor --isolation` on this Firecracker install made 57 machines in 14 minutes, and the virtual machine stopped at its 60th microVM start, as [hosts](/hostbox/spec/hosts/#a-mac-as-a-host) says, so after a reboot doctor's own code ran row 7 alone, as `doctor-fc-room`, and skipped it in the same words, for its crowd of 5 against 6.0 GiB free, exiting 6, the verdict `unproven`.

It then purged and installed with no `--runtime`, so the installer picked Docker, and the suite step with `-k 'dangerous_syscalls or user_namespace_opens'`, as `suite-d-apparmor`, held row 14, and its control, with the seccomp profile off, was unshown: AppArmor's `docker-default` refused the user namespace with `EACCES`, and the kernel's line, `apparmor="DENIED" operation="userns_create"` for the process named `row14-` and the run's id, which reached `dmesg` with no `auditd` running, is in the reason.
