# Performance runs

Every run here came from `hostbox bench`, and the table at the end is generated from the files beside this page. A gate test fails when the two differ.

**The host** is a virtual machine with Ubuntu 24.04 arm64, kernel 6.8, Docker 29.1.3, ext4 on a virtio disk, 8 vCPUs, and 12 GiB, with a pool of 17 slots from `size_pool`. It is not bare metal, its `fsync` may not reach a drive, and these numbers do not transfer to another host.

## Against the bars

Bars are in [performance](/hostbox/spec/performance/#the-numbers-to-hit). Each figure is the median of 10 runs' p50s, with their range. Each run has 20 samples a side, except a burst, which has N, and every run had 0 errors.

| Bar, on Docker | Target | Measured | Verdict |
|---|---|---|---|
| Create to first exec, cold | 300 ms | 190 ms (159 to 231), p95 240. Raw Docker 124 ms | Met here |
| Start to first exec | 250 ms | 139 ms (135 to 194), p95 169 | Met here |
| Stop, with no grace period | 150 ms | 58 ms (55 to 112) | Met here |
| Exec round trip | 30 ms | 27.1 ms (24.7 to 28.7), p95 30.8 | Met here, with `echo <nonce>` so that the output can be checked |
| API overhead on create | 30 ms | 68 ms (45 to 91) | **Missed** |
| API overhead on exec | 5 ms | 1.6 ms (-1.5 to 5.1) | Met here |
| API alone, `fake` runtime | 10 ms | 9.3 ms (8.1 to 19.9), p95 11.6 | Met here, narrowly. 3 of 10 runs were over |
| Machines created per second, 16 at once | 10 | 13.3 (8.7 to 14.9). Raw Docker 18.7 | Met here, with 12 GiB and not the bar's 16 |

Not measured: the warm paths, density, exec with the pool full, install, plug in, and Firecracker on a host with its own `/dev/kvm`.

## Limiters

One at a time, the engine is the floor, and hostbox adds 68 ms. Most of that is two things: accept lists every image to find the template, about 23 ms, and `GET /v1/operations/{id}?wait=` wakes every 50 ms, which puts samples near 160 or 215 ms and little between. At 16 at once the limit is in the engine or its disk, and it is located and not explained. Raw Docker flattens at 17 to 19 creates a second while the host stays 62 percent idle.

## The regression gate

`scripts/bench-compare.sh` ran 20 times with one commit on both sides, 10 rounds of 20 samples a side, on real Docker, with 0 failures. The ratio stayed between 0.83 and 1.06 for `create-exec` and between 0.97 and 1.06 for `exec`. That is this host and not a shared runner, so the `bench` job reports and does not block until `docs/perf/calibration.md` is committed.

## Firecracker, nested

**The host** is a Lima virtual machine on a Mac, with Ubuntu 24.04 arm64, kernel 6.8, 4 vCPUs, and 8 GiB, running KVM nested under Apple's hypervisor, with the host's transparent huge pages at `madvise`. hostbox is a release installed with `--runtime firecracker --pool-gib 20`: Firecracker v1.17.0, the guest kernel 6.1.188, and `base` at 512 MiB and 1 vCPU, with guest memory on transparent huge pages. None of these numbers is a target, and a verdict against a bar holds for this host alone: every guest device is emulated through two hypervisors here, so a host with its own `/dev/kvm` must measure them again.

The runs are `hostbox bench create-exec --runs 1 --samples 6`, one run each, since this virtual machine stops at its 60th guest a boot ([hosts](/hostbox/spec/hosts/#a-mac-as-a-host)) and a run of 20 samples costs 22 guests. With 6 samples the p95 is the slowest. Two kernels ran on one boot of the host, one after the other on one install: the guest kernel `templates/kernel/hostbox.config` builds, and one built from the same pin, compiler, and config less its crypto, SELinux and loop lines. The load average was 1.5 to 1.8 over both. Create to first exec was 130.6 ms at p50 and 132.7 ms at p95 with the first, and 143.3 ms and 152.0 ms with the second. A second pair on the same boot, in the other order and with 2 samples each on an idle host, gave 126.4 ms and 142.7 ms.

In these tables `rest` is the converge less the steps, as `bench` split it when they were measured. It now splits the accept and the converge together, since a step can begin before the create's answer arrives, so a new run's `rest` includes `accept`.

| Part, p50 ms | `hostbox.config` | Less its crypto, SELinux and loop lines |
|---|---|---|
| `accept` | 2.8 | 3.4 |
| `disk` | 2.5 | 2.2 |
| `claim` | 1.9 | 2.0 |
| `jail` | 1.6 | 1.8 |
| `jailer` | 19.8 | 19.2 |
| `boot` | 71.3 | 86.5 |
| `agent` | 3.6 | 4.0 |
| `rest` | 4.0 | 3.9 |
| `exec`, the first | 21.5 | 21.3 |

One more create, with `initcall_debug printk.time=1 log_buf_len=1M` in place of `quiet` on the kernel command line, splits the guest's side of `boot` by its own log:

- The kernel's clock reaches `Run /usr/local/bin/hostbox-agent as init process` at 34.3 ms, against 45.1 ms with the kernel less those lines. The 550 init calls take 15.1 ms, against 26.6 ms for 561. The ten slowest are `virtio_blk_init` 5.2 ms (two disks), `virtio_vsock_init` 3.2, `virtio_mmio_init` 1.1, `inet6_init` 0.7, `inet_init` 0.7, `chr_dev_init` 0.4, `slab_sysfs_init` 0.4, `vmclock_platform_driver_init` 0.3, `pl031_driver_init` 0.3, and `vmgenid_plaform_driver_init` 0.2. Mounting the root after the last of them takes 8.4 ms.
- `random: crng init done` is at 0.000000, before any init call, and `getrandom(32)` as a machine's first exec returned in 1.4 ms.
- From init to the agent listening is about 27 ms: the data disk's ext4 mount is logged at 61.0 ms, and the agent makes its listener after it.

Two more creates were traced with `bpftrace` on the host's monotonic clock, from `hostboxd`'s exec of the jailer: its execs, opens and system calls, Firecracker's opens and its read of the kernel, KVM's first calls, and the guest's MMIO exits. The guest's clock starts at its `time_init`, after its memory and interrupt controller are set up; the host time of that zero is the host time of the guest's read of the PL031's data register less the guest's timestamp on `setting system clock`. The first trace printed every MMIO exit, which slows the guest's side; the second printed only the ones named here.

| From the jailer's exec, ms | First trace | Second trace | What takes it, and what would cut it |
|---|---|---|---|
| Firecracker's exec | 11.3 | 16.5 | The jailer. 7.3 ms of the first trace is one `write` of its pid to the machine cgroup's `cgroup.procs`: the first cgroup migration after an idle spell waits out an RCU grace period, and a bare write here took 5 to 14 ms the first time and 0.03 ms the next. The cgroup2 mount option `favordynmods`, or a jailer that starts Firecracker in the cgroup with `CLONE_INTO_CGROUP`, would remove it. The rest is copying Firecracker's binary into the jail, 0.6 ms, the CPU cache files into its `/sys`, about 1 ms, and the forks for `--daemonize` and `--new-pid-ns` |
| Its config read | 12.8 | 16.7 | Firecracker's own start |
| The VM made | 13.4 | 17.0 | |
| The kernel loaded | 15.2 | 32.4 | One read of the 17.0 MB image into the guest's new memory, 1.2 ms and 14.9 ms: the cost is the host's faults on that memory, on 2 MiB pages where it has them free, and its Normal zone had no free 2 MiB block. A smaller image or a host with free huge pages cuts it |
| The vCPU's first run | 16.2 | 34.9 | |
| The guest's first exit to its interrupt controller | 27.5 | 52.3 | The guest kernel before its clock starts: mapping and setting up its 512 MiB, each first touch a fault through two hypervisors |
| The guest's clock at zero | 37.9 | 58.7 | About 300 exits to the in-kernel GIC as the guest sets it up, each a trap through two hypervisors. A host with its own `/dev/kvm` cuts this and the row above |

In the two traces `hostbox` timed `jailer` at 22.7 and 27.7 ms and `boot` at 94.6 and 95.6 ms. The jailer's parent exits about 11 and 16 ms after its exec, and the guest's first instruction runs while `jailer` still writes `oom_score_adj` and sleeps between its reads.

### Start, exec, and resume

`exec`, `start-exec`, and `resume` ran on one boot of the same virtual machine, one run each, in 27 guests: a run makes one machine to read the host, one warm-up create, and one machine it holds, and then `start-exec` boots once a sample and `resume` starts one Firecracker a sample. The release used the guest kernel `templates/kernel/hostbox.config` builds (sha256 `21bbd659…`). The load average was 1.0 to 1.4 before and after each run, the host's CPUs were about 73 percent idle and 5 to 15 percent waiting on the disk over them, and every run had 0 errors.

| Bar, on Firecracker | Target | Measured here, p50, p95 | Against the bar here | The limiter |
|---|---|---|---|---|
| Exec round trip | 10 ms | 3.7 ms, 4.8 ms. 20 samples of `echo <nonce>` in one running machine | Met | The first exec in a machine that has just booted takes 23.6 ms, the guest's first touch of the pages an exec needs |
| Start to first exec | 500 ms cold | 154.5 ms, 180.0 ms. 6 samples | Met. The 150 ms warm bar has no warm path to measure | `boot` 86.7 ms, 56 percent, and `jailer` 20.1 ms |
| Resume to first exec, 512 MiB | 300 ms | 268.2 ms, 346.7 ms. 10 samples | Met, narrowly | The guest's first touch of each page of memory restored from the image, below |
| Stop, with no grace period | 100 ms | 25.3 ms, 32.0 ms. The stops of `start-exec` | Met | |
| Suspend, 512 MiB | 2 seconds | 272.5 ms, 608.6 ms. The image is 536,877,575 bytes, 512 MiB of memory, every block of it written, and 6.4 KB of state | Met, on a disk that writes and syncs 512 MiB in about a quarter of a second | Writing and syncing the memory |

A resume's total runs from the resume call to the first exec's answer. Its steps, from the operation, with the client's phases:

| Part | p50 ms | p95 ms | Share of the p50 |
|---|---|---|---|
| `accept` | 4.4 | 57.6 | 2% |
| `claim` | 2.6 | 5.1 | 1% |
| `jail` | 2.3 | 3.7 | 1% |
| `jailer` | 19.4 | 25.6 | 7% |
| `load` | 5.9 | 12.6 | 2% |
| `resume` | 3.1 | 4.3 | 1% |
| `wake` | 40.7 | 53.5 | 15% |
| `agent` | 87.2 | 102.4 | 32% |
| `rest` | 5.5 | 8.4 | 2% |
| `exec`, the first | 90.4 | 140.9 | 34% |
| `second_exec`, outside the total | 29.4 | 49.1 | 11% |

`load` stays at 6 ms because Firecracker maps the memory file and reads none of it. The time goes in the guest after it. One more resume, with hostboxd's connects and syncs and the guest's stage-2 faults traced by `bpftrace`, had `wake` 45.4 ms and `agent` 82.1 ms and splits them: the guest agent answers the first vsock connection 45 ms after the resume, `wire.stats` answers 40 ms later, the clock 8 ms after that, the reseed 34 ms after that, and the instance's record syncs in 2 to 3 ms. The guest faulted about 1,190 times in those 127 ms, and 540 times more in its first exec, which took 79 ms: if the faults take all of that time, each first touch of a 4 KiB page of the restored memory costs up to about 100 µs here. The execs after it faulted 33 to 69 times each and took 9 to 22 ms, where a running machine's take 3.7. A start's guest, on transparent huge pages, faulted 876 times through its whole boot and about 111 times in its first exec.

So on this host a resume to first exec costs about 110 ms more than a start to first exec, and keeps the machine's processes for it. hostbox's own part of either path has no sleep or poll to cut: the wake loop retries every 2 ms, and each sync on the resume path, the store's before the launch, the record's after the load, the image's removal, and the record of the ready state, is one a power loss needs.

What a host with its own `/dev/kvm` must measure again: the cost of a page's first touch after a resume, which decides the resume bar; a resume whose image has left the page cache, where each first touch of a page also reads it from disk; and the suspend on a disk near the 300 MB/s the bar assumes, where 512 MiB takes nearly 2 seconds.

## The runs

The generated commit column identifies builds in the original measurements. Those identifiers belong to the archived history.

<!-- Generated by `hostbox bench table`. Do not edit between these lines. -->
| Host | Scenario | Runtime | Commit | Runs | Samples a side | Errors | p50 ms, median (range) | p95 ms, median | Raw p50 ms | Overhead ms | Stop p50 ms | Per second | File |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| arm64 VM, 8 CPUs, 12 GiB | burst n=1 | docker 29.1.3 | 3838568d | 5 | 1 | 0 | 162.1 (149.5 to 286.9) | 162.1 | 122.1 (104.5 to 128.2) | 45.0 (38.4 to 159.8) | none | 3.7, raw 5.6 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=2 | docker 29.1.3 | 3838568d | 5 | 2 | 0 | 213.5 (184.5 to 222.3) | 213.5 | 126.4 (113.3 to 139.8) | 87.3 (58.1 to 99.7) | none | 6.1, raw 10.9 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=4 | docker 29.1.3 | 3838568d | 5 | 4 | 0 | 281.4 (225.4 to 285.8) | 282.2 | 182.5 (157.0 to 214.6) | 69.7 (61.3 to 98.8) | none | 8.8, raw 14.5 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=8 | docker 29.1.3 | 3838568d | 5 | 8 | 0 | 419.1 (355.8 to 486.1) | 426.9 | 314.7 (276.5 to 345.6) | 104.3 (79.2 to 142.1) | none | 12.2, raw 17.5 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=16 | docker 29.1.3 | 3838568d | 5 | 16 | 0 | 761.9 (677.1 to 840.4) | 789.5 | 594.1 (548.1 to 718.2) | 172.3 (43.7 to 185.5) | none | 13.6, raw 19.1 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=32 | docker 29.1.3 | 3838568d | 5 | 32 | 0 | 1072.3 (925.9 to 4405.5) | 2165.8 | 1140.4 (1043.0 to 1258.4) | -37.2 (-166.4 to 3147.1) | none | 12.6, raw 19.4 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=1 | docker 29.1.3 | 9021caca | 5 | 1 | 0 | 166.9 (159.6 to 253.5) | 166.9 | 129.5 (113.5 to 147.6) | 42.5 (31.5 to 105.9) | none | 3.6, raw 5.6 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=2 | docker 29.1.3 | 9021caca | 5 | 2 | 0 | 223.8 (220.8 to 239.6) | 223.9 | 136.1 (133.6 to 161.9) | 86.0 (58.8 to 103.4) | none | 6.0, raw 9.6 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=4 | docker 29.1.3 | 9021caca | 5 | 4 | 0 | 285.6 (233.8 to 347.7) | 289.1 | 195.3 (165.2 to 226.0) | 92.6 (58.4 to 139.4) | none | 9.8, raw 13.3 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=8 | docker 29.1.3 | 9021caca | 5 | 8 | 0 | 470.9 (415.8 to 515.0) | 485.1 | 314.6 (303.5 to 393.2) | 116.9 (112.3 to 200.5) | none | 11.2, raw 17.1 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=16 | docker 29.1.3 | 9021caca | 5 | 16 | 0 | 800.9 (726.0 to 1340.3) | 835.6 | 657.2 (522.9 to 1043.9) | 203.1 (137.7 to 296.3) | none | 13.1, raw 18.2 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | burst n=32 | docker 29.1.3 | 9021caca | 5 | 32 | 0 | 1090.4 (1063.8 to 1272.7) | 2180.2 | 1233.3 (1124.1 to 1310.8) | -53.9 (-180.2 to -19.8) | none | 13.0, raw 17.9 | [burst.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/burst.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | create-exec | docker 29.1.3 | 3838568d | 5 | 20 | 0 | 187.2 (159.0 to 216.1) | 244.4 | 122.3 (113.2 to 132.6) | 64.9 (45.7 to 83.5) | none | none | [create-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/create-exec.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | create-exec | docker 29.1.3 | 9021caca | 5 | 20 | 0 | 215.7 (167.0 to 230.8) | 236.5 | 125.1 (120.5 to 147.3) | 82.1 (44.9 to 91.2) | none | none | [create-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/create-exec.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | exec | docker 29.1.3 | 3838568d | 5 | 20 | 0 | 26.6 (24.7 to 28.0) | 30.4 | 25.3 (24.1 to 26.2) | 1.5 (-1.5 to 3.9) | none | none | [exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/exec.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | exec | docker 29.1.3 | 9021caca | 5 | 20 | 0 | 28.0 (24.9 to 28.7) | 31.3 | 25.4 (23.3 to 26.2) | 1.7 (-0.5 to 5.1) | none | none | [exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/exec.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | fake | fake | 3838568d | 5 | 20 | 0 | 8.7 (8.1 to 9.2) | 10.5 | none | none | none | none | [fake.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/fake.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | fake | fake | 9021caca | 5 | 20 | 0 | 10.1 (9.5 to 19.9) | 16.9 | none | none | none | none | [fake.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/fake.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | raw | docker 29.1.3 | 3838568d | 5 | 20 | 0 | none | none | 110.6 (105.1 to 112.9) | none | none | none | [raw.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/raw.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | raw | docker 29.1.3 | 9021caca | 5 | 20 | 0 | none | none | 110.8 (106.5 to 114.7) | none | none | none | [raw.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/raw.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | start-exec | docker 29.1.3 | 3838568d | 5 | 20 | 0 | 139.1 (136.6 to 155.0) | 201.7 | 115.8 (111.2 to 124.7) | 25.3 (22.3 to 30.3) | 57.3 (55.8 to 108.8) | none | [start-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/start-exec.jsonl) |
| arm64 VM, 8 CPUs, 12 GiB | start-exec | docker 29.1.3 | 9021caca | 5 | 20 | 0 | 139.0 (134.6 to 193.9) | 147.7 | 115.3 (103.8 to 151.6) | 25.0 (21.1 to 42.3) | 107.6 (54.8 to 112.0) | none | [start-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04/start-exec.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | create-exec | firecracker Firecracker v1.17.0 | 67cf6862 | 1 | 6 | 0 | 144.1 (144.1 to 144.1) | 151.2 | none | none | none | none | [create-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/create-exec.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | create-exec | firecracker Firecracker v1.17.0 | d56ab759 | 1 | 6 | 0 | 143.3 (143.3 to 143.3) | 152.0 | none | none | none | none | [create-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/create-exec.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | create-exec | firecracker Firecracker v1.17.0 | 38ad66d5 | 1 | 6 | 0 | 130.6 (130.6 to 130.6) | 132.7 | none | none | none | none | [create-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/create-exec.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | exec | firecracker Firecracker v1.17.0 | d556724d | 1 | 20 | 0 | 3.7 (3.7 to 3.7) | 4.8 | none | none | none | none | [exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/exec.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | resume | firecracker Firecracker v1.17.0 | d556724d | 1 | 10 | 0 | 268.2 (268.2 to 268.2) | 346.7 | none | none | none | none | [resume.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/resume.jsonl) |
| arm64 VM, 4 CPUs, 8 GiB | start-exec | firecracker Firecracker v1.17.0 | d556724d | 1 | 6 | 0 | 154.5 (154.5 to 154.5) | 180.0 | none | none | 25.3 (25.3 to 25.3) | none | [start-exec.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/lima-ubuntu-24.04-nested/start-exec.jsonl) |
<!-- End of the generated table. -->
