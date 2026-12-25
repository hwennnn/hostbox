# From a fresh host to an agent's first task

`scripts/first-task.py` runs on the computer the agent runs on, with `hostbox` on `PATH` and SSH to a host with no hostbox, and writes one JSON line per run. Each stage is timed alone, in seconds. `install` is `sudo sh install.sh --from TARBALL --yes` on the host over SSH, from a release tarball already on the host: installing the packages the host lacks, Docker among them, checking and unpacking the tarball, the host install, `hostboxd` started, and its self-test. `connect` is `hostbox connect ssh://USER@HOST` in a client home of its own, which pairs over SSH and saves the host, then `hostbox token create`, the agent token. `mcp` is `hostbox mcp` started with that token, as an agent client starts it, and `initialize`. `task` is `create_machine`, `exec` of a command that writes a file, and `read_file` of that file, checked against what was written. `desktopBuild` is `sudo hostbox template build desktop` on the host, since a release does not carry `desktop`. `desktop` is the same task in a machine made from `desktop`, then `desktop_start` and `desktop_screenshot`, checked to be a PNG. `total` is `install`, `connect`, `mcp`, and `task`; `desktopTotal` is `install`, `connect`, `mcp`, `desktopBuild`, and `desktop`. Deleting the machines and revoking the two tokens afterwards, the agent token and the `paired-` one `hostbox connect` makes, are not timed.

## Ubuntu 24.04 in a Lima virtual machine, Docker

Each run had a virtual machine of its own, made just before it on a Mac with `limactl create --plain template:ubuntu-24.04` (4 vCPUs, 6 GiB, 40 GiB of disk) and started: Lima's Ubuntu 24.04.5 LTS arm64 cloud image as it boots, with no Docker or containerd, no mounts from the Mac, and no `/dev/kvm`, so the runtime is Docker. It carries `nftables` and `xfsprogs`. The install fetched Ubuntu's package lists and `docker.io` 29.1.3 from the network. Before each run the release tarball, 0.1.0 built from this checkout with Docker alone, was copied to the host's `/tmp`. The client was this checkout's `hostbox` on the Mac, reaching the host over SSH through Lima's forward of a port on the Mac's loopback. The runs are in [docker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-ubuntu-24.04/docker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 47.16 | 0.97 | 0.10 | 0.22 | 48.45 | 127.99 | 0.36 | 176.58 |
| 2 | 45.57 | 0.63 | 0.10 | 0.22 | 46.52 | 123.12 | 0.40 | 169.82 |

## Four more rows, once each, Docker

Each row below had a virtual machine of its own, made just before its run on the same Mac with `limactl create --plain` from Lima's template for that system (4 vCPUs, 6 GiB, 40 GiB of disk) and deleted after it: the system's arm64 cloud image as it boots, with no mounts from the Mac and no `/dev/kvm`, so the runtime is Docker. Each ran the release tarball 0.1.0 built from the 2026-12-09 source with Docker alone, built once in another virtual machine and copied to each host's `/tmp`. The client was the Mac, as above. After each run the release's `self-test` file on the host read `passed`, both tokens were revoked, and no machine was left.

Ubuntu 22.04.5 LTS, kernel 5.15.0-194, systemd 249, with `nftables` and `xfsprogs` in the image and no engine. The install fetched Ubuntu's `docker.io` 29.1.3, on the containerd image store. The run is in [docker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-ubuntu-22.04/docker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 61.46 | 1.08 | 0.11 | 0.18 | 62.83 | 122.98 | 0.36 | 185.99 |

Debian 13, kernel 6.12.111, systemd 257, with no engine, no `nftables`, and no `xfsprogs` in the image. The install fetched Debian's `docker.io` 26.1.5, on the classic image store, and the two tools. The run is in [docker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-debian-13/docker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 92.53 | 0.67 | 0.10 | 0.27 | 93.57 | 109.66 | 0.44 | 203.40 |

Debian 12, kernel 6.1.0-53, systemd 252, with no `nftables` and no `xfsprogs` in the image. With no engine the installer stopped before any change, naming `docker-ce` from Docker's apt repository, since Debian's own `docker.io` is 20.10. Installing `docker-ce` 29.10.1 from there, on the containerd image store, took 57 seconds, not in the run. The run is in [docker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-debian-12/docker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 18.27 | 0.65 | 0.11 | 0.22 | 19.25 | 115.77 | 0.40 | 135.20 |

Rocky Linux 9.9, kernel 5.14.0-741.22.1, systemd 252, SELinux enforcing, an XFS root, and no `nftables` in the image. With no engine the installer stopped before any change, naming `docker-ce` from Docker's RHEL repository, since the system packages none. Installing `docker-ce` 29.10.1 from there, on the containerd image store, took 41 seconds, not in the run. The run is in [docker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-rocky-9/docker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 15.00 | 0.73 | 0.10 | 0.30 | 16.13 | 117.89 | 0.53 | 134.25 |

## Ubuntu 24.04 in a Lima virtual machine with nested KVM, Firecracker

Each run had a virtual machine of its own, made just before it on the same Apple silicon Mac, with `limactl create --plain --vm-type vz --nested-virt template:ubuntu-24.04` (4 vCPUs, 8 GiB, 40 GiB of disk), and deleted after it: Ubuntu 24.04.5 LTS arm64, kernel 6.8.0-142, systemd 255, with `nftables` and `xfsprogs` and no engine, and with `/dev/kvm`, so each machine is a microVM nested in that virtual machine. Each ran the release tarball 0.1.0 built from the 2026-12-09 source with `HOSTBOX_KERNEL` and `HOSTBOX_AGENT`, so it carries Firecracker v1.17.0, its jailer, the guest kernel 6.1.188, and `base.ext4`, built once in another virtual machine and copied to each host's `/tmp`. The script ran with `--runtime firecracker`. The install fetched no package, since a Firecracker host needs no engine, booted the test microVM, which it must before it picks Firecracker, and its `self-test` file read `passed`, which takes an exec in a guest; `hostbox host status` said `runtime firecracker` and `Isolation: virtual machine`, nested. The client was the Mac, as above. After each run both tokens were revoked and no machine was left. The runs are in [firecracker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-ubuntu-24.04-firecracker/firecracker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 34.12 | 1.93 | 0.55 | 0.36 | 36.96 | failed | - | - |
| 2 | 44.42 | 0.87 | 0.12 | 0.30 | 45.71 | failed | - | - |

`desktopBuild` failed on each host as it must, since the host has no engine: `sudo hostbox template build desktop` said `template build needs Docker, which this host lacks: install Docker's engine, or on a Docker host, ...` and exited 1. On the same hosts, by hand after each run, `apt-get update` and `apt-get install docker.io`, Ubuntu's 29.1.3, took 53.45 and 33.92 seconds; then `sudo hostbox template build desktop` built `desktop` on the release's `base` and exported it as a Firecracker root of 1.6 GB in 233.64 and 214.53 seconds; then `hostbox create --template desktop` took 0.53 and 0.61, the same `exec` 0.09 and 0.13, `hostbox desktop start` 0.43 and 0.91, and `hostbox desktop screenshot` 0.15 and 0.22, each a 1280 by 800 PNG. The first screenshot was black; one taken 15 seconds later showed Chromium's window. Through the run the Mac's load average was 10 to 12, from other work: two other runs made the same way that hour, not in the file since their lines hold no `total`, took 20.05 and 20.43 seconds to install, with the first task done 21.6 and 21.5 seconds after the install began, and 181 and 204 seconds to build `desktop` once Docker was there.

## Ubuntu 22.04 and Debian 13 in a Lima virtual machine with nested KVM, Firecracker and the installer's pick

On 2026-12-12, each run had a virtual machine of its own, made just before it on an Apple silicon Mac with `limactl create --plain --vm-type vz --nested-virt --cpus 4 --memory 8 --disk 25` from Lima's template for that system and deleted after it, each with `/dev/kvm`. Each ran the release tarball 0.1.0 built from the 2026-12-12 source with `HOSTBOX_KERNEL` and `HOSTBOX_AGENT`, carrying Firecracker v1.17.0, the guest kernel 6.1.188 built from its pin, and `base.ext4`, built once in another virtual machine and copied to each host's `/tmp` in under 2.2 seconds. The client was the Mac, as above, with a load average of 3 to 7. Every install passed its self-test, and after each run both tokens were revoked and no machine was left.

With `--runtime firecracker`, on Ubuntu 22.04.5 LTS, kernel 5.15.0-194, systemd 249, the install fetched no package and the first task, in a microVM, was done 18.6 seconds after the install began. `desktopBuild` failed as it must on a host with no engine. Ubuntu's `docker.io` 29.1.3, installed by hand afterwards, took 32.5 seconds, and `sudo hostbox template build desktop` then built and exported `desktop` in 85.4. The run is in [firecracker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-ubuntu-22.04-firecracker/firecracker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 17.68 | 0.64 | 0.10 | 0.22 | 18.64 | failed | - | - |

With `--runtime firecracker`, on Debian 13, kernel 6.12.111, systemd 257, whose `/tmp` is a tmpfs, the first task was done 23.4 seconds after the install began. Debian's `docker.io` 26.1.5, installed by hand afterwards, took 41.5 seconds, and building and exporting `desktop` 59.4. The run is in [firecracker.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-debian-13-firecracker/firecracker.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 22.32 | 0.69 | 0.10 | 0.31 | 23.42 | failed | - | - |

With no `--runtime`, the installer picks Docker on these hosts, though `/dev/kvm` works, since Apple's hypervisor ends a host at its 60th microVM, as [hosts](/hostbox/spec/hosts/#picking-the-runtime) says, and the install's last lines say so. On another fresh Ubuntu 22.04 host, made the same way, the install fetched Ubuntu's `docker.io` 29.1.3. The run is in [docker-kvm.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-ubuntu-22.04/docker-kvm.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 46.62 | 1.46 | 0.12 | 0.23 | 48.43 | 58.11 | 0.46 | 106.77 |

On another fresh Debian 13 host, made the same way, the install fetched Debian's `docker.io` 26.1.5, on the classic image store. The run is in [docker-kvm.jsonl](https://github.com/hwennnn/hostbox/blob/main/docs/perf/first-task/lima-debian-13/docker-kvm.jsonl).

| Run | `install` | `connect` | `mcp` | `task` | `total` | `desktopBuild` | `desktop` | `desktopTotal` |
|---|---|---|---|---|---|---|---|---|
| 1 | 34.13 | 0.69 | 0.09 | 0.32 | 35.23 | 33.16 | 0.56 | 68.63 |

What these do not cover: the download of the tarball, and building it; a network between client and host, as the Mac reached each host over its loopback; the screen's first drawing, as the screenshot is the first PNG the screen answers with; where the time inside `install` goes, as the install's own output is not kept; amd64, Amazon Linux 2023, and Firecracker on a host that is not itself a virtual machine; and more than one run of each row but Ubuntu 24.04.
