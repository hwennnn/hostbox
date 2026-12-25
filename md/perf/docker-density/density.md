# What an idle Docker machine costs the host

Idle `base` machines of 256 MiB and a 1 GiB disk, made one at a time through the API on a Docker install, with the host's memory read after each. The raw samples are in [`density.json`](https://github.com/hwennnn/hostbox/blob/main/docs/perf/docker-density/density.json), one line per pass, and the driver that took them is [`density.py`](https://github.com/hwennnn/hostbox/blob/main/docs/perf/docker-density/density.py). The value they give `overhead_mib` is in [runtime](/hostbox/spec/runtime/#what-each-runtime-can-do).

**The host.** A Lima virtual machine under Apple's hypervisor: Ubuntu 24.04 arm64, kernel 6.8, 4 vCPUs, 5,910 MiB of `MemTotal` and no swap, ext4 on a virtio disk, and Ubuntu's `docker.io`, Docker 29.1.3. hostbox is a release built from the 2026-12-09 source installed with `--runtime docker`, whose pool is 7 slots, 3,840 MiB, 24 vCPUs on 3 CPUs, and 13 GiB of disks. The virtual machine shares the Mac's CPUs with other work, at a load average of 6 to 10 through the runs, and a guest under Apple's hypervisor sees no steal time, so the exec times below are not those of a quiet host. Memory is not shared that way, and the memory numbers do not depend on it.

**The runs.** `sudo python3 density.py OUT MODE MAX [--busy]`, on a kept-alive connection to `hostboxd` with the owner token. Each machine is created with `failFast`, waited for, and left 3 seconds, and then the driver records `/proc/meminfo`, each machine's cgroup `memory.current` and `memory.stat`, the proxy's, the `memory.current` of `docker.service`, `containerd.service`, `hostboxd.service`, and `hostbox.slice`, the `Rss` and `Pss` of `dockerd`, `containerd`, and `hostboxd`, and of each container's `containerd-shim-runc-v2`. It records it twice: as it is, and after `sync` and `drop_caches`, which no setting keeps. Every step drops the caches, so each "as it is" sample comes 3 seconds and one create after the drop of the step before: it is not a pass with the caches left alone, and no such pass was run. The installed pass fills the pool as installed. The raised pass ran with `max_instances` 64, `mem_budget_mib` 16384, `vcpu_budget` 64, and `disk_budget_gib` 80 written into `config.toml` and `hostboxd` restarted, so that 64 machines give a slope rather than 7 points of noise; the installed values were put back after it. `none` ran once and `allowlist` twice in the raised pass; the first `none` and `allowlist` passes ran before the driver found the proxy's cgroup under `system.slice`, so the proxy has no row in them.

**The installed pool refuses the eighth machine**, in both modes, with `503 no_capacity`, at 1,792 of 3,840 MiB: `max_instances`, sized for 512 MiB machines, binds, not memory. A 256 MiB machine takes a whole slot.

## Per machine

The least-squares slope over 0 to 64 machines in the raised pass, in MiB per machine, as it is, a step after the last drop / after `drop_caches`:

| | `none` | `allowlist`, first | `allowlist`, second |
|---|---|---|---|
| What the host lost, `MemTotal` less `MemAvailable` | 7.37 / 7.25 | 7.65 / 8.17 | 7.13 / 7.05 |
| The machine's own cgroup, `memory.current` | 1.32 / 1.27 | 1.29 / 1.46 | 1.29 / 1.27 |
| **Beyond the machine's cgroup** | **6.05 / 5.98** | **6.37 / 6.71** | **5.83 / 5.79** |
| `containerd.service`, which holds each container's shim | 5.05 / 4.97 | 4.91 / 5.14 | 4.99 / 4.93 |
| of which the shim's `Pss` (its `Rss` is 10.9) | 4.30 / 4.28 | 4.27 / 4.28 | 4.29 / 4.29 |
| `docker.service`, the engine's record of the container | 0.66 / 0.63 | 0.62 / 0.65 | 0.59 / 0.61 |
| `hostboxd.service` | 0.07 / 0.07 | 0.01 / 0.02 | -0.01 / 0.01 |

What none of those cgroups is charged with, the kernel's memory for each container's namespaces and cgroups, is the rest, about 0.3 MiB. An idle machine's own 1.3 MiB is its process 1 and a `sleep`, 0.9 MiB of anon, and 0.4 MiB of the kernel's. The proxy is 14 to 17 MiB with no machine and with 64: joining 64 machine networks added 24 KiB to it, so it is a cost per host, not per machine. The largest figure, 6.71, is from a sample after `drop_caches` in which 43 machines were caught re-reading `sleep` from disk, so it is the high end.

**`overhead_mib` on Docker is 7**, the most measured beyond the machine's cgroup, 6.71 MiB, rounded up. A slot of a default machine reserves 519 MiB.

**Idle machines per GiB.** At 7.05 to 8.17 MiB each, with the machine's own, this host holds 125 to 145 idle machines per GiB of memory: 64 of them took 0.45 to 0.80 GiB, and `MemAvailable` never came near 600 MiB. The pool admits by each machine's limit, not by what it uses, so the installed pool holds 7.

## Exec with the pool full

`echo <nonce>`, checked, 20 times in each of the 7 machines of the installed pool, round robin, with none, 1, 4, and all 7 of them running `sha256sum /dev/zero` as a job. An exec in a spinning machine waits on that machine's own 1 vCPU, so the idle ones and the spinning ones are told apart. p95 in ms:

| | `none` | `allowlist` |
|---|---|---|
| One machine alone | 17.8 | 20.9 |
| 7 idle | 19.4 | 16.4 |
| 1 spinning: the 6 idle / the spinning one | 19.9 / 23.6 | 17.8 / 17.3 |
| 4 spinning: the 3 idle / the spinning ones | 46.6 / 58.6 | 43.1 / 59.2 |
| All 7 spinning | 107.9 | 101.3 |

With 4 of 7 machines spinning, an idle machine's exec p95 is 2.6 and 2.1 times the one machine's alone, a miss of the bar of 2 here. Four spinning machines fill the 3 CPUs of the slice, and the exec's own process runs in its machine's cgroup on those CPUs; the p50 rose with it, from 16 to 32 ms. In the raised pass, 64 idle `allowlist` machines gave 18.7 ms, and 64 spinning 784 ms, on a pool of 64 vCPUs that an install would cap at 24.

**Not settled here:** the sized host of the scale rows, which has more CPUs than a busy Mac lends this virtual machine; whether the exec misses on a quiet host; and what a machine costs that uses its memory.
