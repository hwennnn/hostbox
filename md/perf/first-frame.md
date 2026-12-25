# Where a new desktop's first screen goes

The raw runs are not in this repository.

[`first_frame.py`](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-frame/first_frame.py), run as root on an installed host with the install's Python, makes a `desktop` machine with a 1 GiB disk through the API, starts its screen with `desktop start`, and takes a screenshot every 0.5 s until one is drawn as `scripts/journey.sh` reads it, 32 byte values or more in the PNG's filtered rows, then deletes the machine. It prints one JSON line a run. Under `at` is each moment in seconds from the create request: `running`, when the create's operation ended; `asked` and `answered`, the `desktop start` request and its answer; `drawn`, the end of the first drawn screenshot; and from the guest's own clock, by each process's start time in `/proc` and the guest's boot time, `init`, process 1, `Xvnc`, `openbox`, `broker`, the broker that starts Chromium and `chromium`, the same process, and `zygote`, `gpu`, and `renderer`, Chromium's first process of each type. `steps` is the create's runtime steps in ms, `cpu` each kind of process's CPU seconds by the first drawn screenshot, `disks` what the guest's root disk `vda` and data disk `vdb` did from the start request to then, and `load` the host's load average. On Docker `vda` is the host's own disk, the boot time is the host's, and `init` is not the guest's.

## Debian 13 in a Lima virtual machine, Firecracker under nested KVM, then Docker

One virtual machine, made on an Apple silicon Mac with `limactl create --plain --vm-type vz --nested-virt --cpus 4 --memory 8 --disk 25 template:debian-13`: Debian 13.7, kernel 6.12.111, with `docker.io` 26.1.5 from Debian. It built the guest kernel 6.1.188 in 221 s and a release tarball 0.1.0 built from the 2026-12-12 source carrying Firecracker v1.17.0, the kernel, and `base.ext4` in 85 s, installed it with `--runtime firecracker` in 25 s, and built `desktop` in 76 s. After it booted again, `first_frame.py 5` ran with the Mac's load average at 7.7 to 8.3, with the original Chromium settings. Then `hostbox template build desktop --dockerfile` built `desktop` from the 2026-12-12 version of `templates/desktop`, whose Chromium starts with `--disable-gpu`, and five more ran, at 3.6 to 4.3, with GPU acceleration disabled. A purge, an install of the same tarball with `--runtime docker` in 19 s, and the same two builds repeated the before and after comparison on Docker, at 3.3 to 3.9. Each figure is the median of five runs, with their range, in seconds from the create.

| | Firecracker before | Firecracker after | Docker before | Docker after |
|---|---|---|---|---|
| Create answered, `running` | 0.28 (0.27 to 0.34) | 0.22 (0.19 to 0.23) | 0.21 (0.17 to 0.24) | 0.21 (0.15 to 0.21) |
| `desktop start` asked | 0.37 (0.37 to 0.46) | 0.30 (0.28 to 0.32) | 0.28 (0.22 to 0.28) | 0.26 (0.19 to 0.27) |
| `Xvnc` started | 0.44 (0.43 to 0.57) | 0.36 (0.34 to 0.38) | 0.36 (0.29 to 0.38) | 0.35 (0.28 to 0.37) |
| The broker and Chromium started, once `Xvnc` answers | 0.67 (0.67 to 0.83) | 0.50 (0.47 to 0.53) | 0.46 (0.40 to 0.49) | 0.45 (0.39 to 0.49) |
| `desktop start` answered | 0.90 (0.89 to 1.05) | 0.62 (0.59 to 0.71) | 0.62 (0.55 to 0.64) | 0.61 (0.54 to 0.64) |
| Chromium's GPU process started | 3.03 (3.02 to 3.11) | 3.04 (2.92 to 3.04) | 0.58 (0.53 to 0.61) | 0.57 (0.51 to 0.61) |
| Its first renderer started | 5.83 (5.80 to 5.91) | 4.35 (4.32 to 4.43) | 0.64 (0.59 to 0.68) | 0.62 (0.56 to 0.66) |
| First drawn screenshot | 7.12 (6.81 to 7.19) | 5.70 (5.35 to 5.77) | 1.28 (1.21 to 1.29) | 1.28 (1.21 to 1.29) |
| First drawn, from `desktop start` | 6.70 (6.34 to 6.82) | 5.42 (5.06 to 5.46) | 1.00 (0.99 to 1.01) | 1.02 (1.01 to 1.03) |
| Read from the root disk by then | 374 to 392 MiB in 9,220 to 10,268 reads | 303 to 320 MiB in 8,036 to 9,010 | none | none |
| CPU of Chromium's processes, of its GPU process | 3.8 to 4.2 s, 0.92 to 1.0 | 2.4 to 3.2 s, 0.09 to 0.11 | 0.6 to 0.7 s, 0.05 to 0.06 | 0.6 s, 0.01 |

On Firecracker the create's `boot` step, from the jailer's start to the guest agent's first answer, took 132 to 222 ms and `jailer` 24 to 45 ms, and the guest's process 1 started 0.09 to 0.21 s after the create was asked. On Docker the screenshot every 0.5 s sets the first drawn one: the first after the start's answer is not drawn, and the next is.

The microVM's 2 vCPUs were never the limit: Chromium used 4 s of CPU in 6.5 s. Its root disk was. In one more start of `desktop` as built, with `strace -f` on the VMM, which slowed it to 7.5 s, the guest read 389 MiB of the root file, mapped to files through `filefrag` on the root mounted read-only: 218 MiB of Chromium's 294 MiB binary; 59 MiB of `libLLVM.so.19.1`, 11 MiB of `libgallium`, and 1.3 MiB of `libz3`, which the GPU process loads for Mesa's software renderer, llvmpipe, from 3.6 s after the start; 96 MiB of 834 other files; and 3 MiB of the filesystem's own blocks. The reads ran at 30 MiB/s in the first second, at up to 100 MiB/s while the byte bucket's first 50 MiB lasted, and from 2.8 s after the start at 50 MiB/s, with the rate limiter's timer firing, until the first frame. Each drive's limiter has a byte bucket of 50 MiB/s and an operation bucket of 2,000 a second, as [isolation](/hostbox/spec/isolation/#the-attacks) says.

Three more experiments ran twice per configuration on Firecracker.

**Chromium flags.** The first compared four builds. Three used templates `FROM desktop` that add one flag through `/etc/chromium.d`, `--use-angle=swiftshader` as `d-angle`, 7.08 and 7.21 s, 352 MiB, `--disable-gpu` as `d-nogpu`, 5.47 and 5.58 s, 310 MiB, and `--disable-gpu-compositing` as `d-nocomp`, 6.74 and 7.16 s, 374 and 395 MiB, against `desktop` as built, 6.92 and 7.14 s. In `d-angle`, `d-nogpu`, and `desktop`, a page served from the guest found no WebGL.

**Read-ahead.** The second used `d-nogpu` with a guest agent that sets `vda`'s `read_ahead_kb`, swapped into the root with `debugfs`: 16 KiB read 220 MiB in 20,217 reads and drew at 9.58 s, 32 KiB read 254 MiB in 14,347 and drew at 6.69 s, against the kernel's 128 KiB.

**Disk throttling.** The third compared a root drive without a rate limiter to one with a `one_time_burst` of 1 GiB and 20,000 operations on both of its buckets, each set in the installed runtime with `hostboxd` restarted: `desktop` drew at 4.36 to 4.43 s with either, and `d-nogpu` at 3.00 to 3.84 s.

## `Xvnc`'s readiness through `-displayfd`

A fresh virtual machine of the same kind, Debian 13.7 with `docker.io` 26.1.5, built the guest kernel in 297 s and a release tarball 0.1.0 built from the 2026-12-12 source in 110 s, and installed it with `--runtime firecracker`. There `hostbox template build desktop` built `desktop` from the release's sources, whose script waits for `Xvnc` by asking `xdotool getdisplaygeometry` every 0.1 s, and `hostbox template build d-dfd --dockerfile` built `d-dfd` from the 2026-12-16 version of `templates/desktop`, whose script waits on `Xvnc`'s `-displayfd`; the two differ in that script alone, and `Xvnc` is TigerVNC 1.15.0. After a reboot, `first_frame.py 1` ran 15 times on each, the two taking turns on Firecracker. A purge, an install with no `--runtime`, which picked Docker, the same two builds, and a reboot repeated the comparison of polling and `-displayfd` on Docker. The guest's load average was 0.7 to 2.3 on Firecracker and 0.2 to 4.0 on Docker, and the Mac's 10 to 25. Each figure is the median of 15 runs, with their range, in seconds from the create.

| | Firecracker, `xdotool` | Firecracker, `-displayfd` | Docker, `xdotool` | Docker, `-displayfd` |
|---|---|---|---|---|
| `Xvnc` started | 0.52 (0.41 to 1.25) | 0.51 (0.43 to 0.86) | 0.48 (0.36 to 2.23) | 0.49 (0.42 to 0.61) |
| Openbox, the broker, and Chromium started | 0.76 (0.64 to 1.83) | 0.68 (0.59 to 1.24) | 0.59 (0.47 to 2.35) | 0.51 (0.43 to 0.63) |
| From `Xvnc`'s start to Openbox's | 0.23 (0.22 to 0.58) | 0.17 (0.15 to 0.38) | 0.11 (0.10 to 0.13) | 0.01 (0.01 to 0.02) |
| `desktop start` answered, from its ask | 0.54 (0.42 to 1.13) | 0.53 (0.47 to 1.18) | 0.39 (0.34 to 0.55) | 0.30 (0.26 to 0.33) |
| First drawn, from `desktop start` | 6.54 (5.11 to 10.00) | 6.80 (5.12 to 10.21) | 1.08 (1.02 to 3.59) | 0.98 (0.96 to 2.76) |

The wait for `Xvnc` came down from 0.23 to 0.17 s on Firecracker, where every run with `xdotool` took 0.22 s or more and 12 of 15 with `-displayfd` 0.20 s or less, and from 0.11 to 0.01 s on Docker, where the poll's first `sleep 0.1` came before any answer. On Docker `desktop start` answered 0.09 s sooner, every run with `-displayfd` within 0.33 s and every run with `xdotool` at 0.34 s or later. On Firecracker it answered no sooner, and the first frame, which waits on 286 to 311 MiB of reads from the root drive in every run, moved within its own spread.
