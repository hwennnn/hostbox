# What a desktop machine costs its host

The raw runs are not in this repository.

`scripts/desktop-cost.py` runs as root on a Docker or Firecracker install, with the install's own Python, and drives one desktop machine through the API as an agent does: it creates the machine with `failFast`, egress `none`, and a 1 GiB disk, starts its screen, waits until `browser_snapshot` answers, opens the case's pages, waits 60 seconds, and then samples the machine's cgroup, the container's on Docker and the microVM's on Firecracker, which holds Firecracker and so the guest's memory, every 10 seconds for the window: `memory.current`, `memory.peak`, `anon`, `file`, and `shmem` of `memory.stat`, `usage_usec` of `cpu.stat`, `oom_kill` of `memory.events`, and the `Pss` of each process in it, grouped by what it is, Chromium's by `--type`, and the bytes in and out of the network namespace of its first process, loopback aside. Around the window it reads the CPU of `hostboxd.service`, `docker.service`, and `containerd.service`; after it, the bytes the machine's disk and memory image take on the host's disk, the tabs, the kernel's OOM lines, the pool's slots, and `MemAvailable`. Each run drops the page cache before its create, so the machine is charged for the files it reads, as the first desktop on a host is. It writes one JSON object and deletes the machine, or with `--keep` leaves it running.

The pages come from a server the run starts in the guest with `hostbox-job`, so egress stays `none` and the pages are the same on every run. An ordinary page, `/plain`, is 30 paragraphs of text, about 18 KB. A heavy page, `/heavy?n=N`, is 2,000 table rows and 1,500 paragraphs, about 1.4 MB of HTML, a script of 3.5 MB that builds 100,000 objects and a map of them, and six 1280 by 800 canvases filled with noise, after which it adds `painted 6` to its title, as the tabs each run lists after its window show. That is more script and more decoded pixels than most pages a browser agent opens, which makes it a fair stand-in for one with real weight; it leaves out what a real site adds besides, iframes from other sites, each in a renderer of its own, ads, and video. Tabs open from an index page by a click on a link with `target=_blank rel=noopener`, so each gets its own renderer, as a tab opened at an address does. `/anim` draws 300 moving circles on a full-window canvas every frame. `/form` has a text field and a button.

| Case | Command | Window |
|---|---|---|
| idle | `desktop-cost.py OUT idle`: the screen with its one blank tab | 5 min |
| plain | `plain`: `/plain` in the one tab | 5 min |
| tabs | `tabs --tabs N`: N heavy pages, one a tab | 5 min |
| anim | `anim`: `/anim` in the one tab | 5 min |
| loop | `loop`: once a second, `browser_navigate` to `/form`, `browser_snapshot`, a click on the button and `type` into the field by reference, and `desktop_screenshot` | 5 min |
| watch | `--watch` on any case: a viewer on `GET /v1/machines/{id}/vnc`, which speaks RFB as the viewer page does and, as the page does, asks for the next update once the last has come whole and no sooner than 100 ms after the last ask, so a still screen holds one ask; the window starts 10 s after it connects, so it leaves out the first frame | the case's |
| bare | `bare`: the screen started and then stopped, the machine running | 5 min |
| resumed | `resumed`, on Firecracker: `/plain` in the one tab and 64 MiB of random bytes in `/dev/shm`, hashed; then twice a suspend, the bytes the memory image holds on disk and its files' sizes, a resume, the first `browser_snapshot`, and the hash again | none |
| stopped, suspended | `stopped` or `suspended`: the machine stopped, or on Firecracker suspended, after its screen ran; the window reads `hostboxd` and what the machine holds on disk | 5 min |
| allow | `--allow HOST` on any case: egress `allowlist` with that one host rather than `none`, so the machine has a network to count | the case's |
| settle | `--settle S` on any case: S seconds between the pages and the window rather than 60 | |
| smaller | `--template desktop-small --mem-mib M`, from `FROM hostbox-template-desktop:latest` and `LABEL hostbox.min_mem_mib=512` built with `sudo hostbox template build desktop-small --dockerfile PATH`, since `desktop` asks 2048 MiB | 2 min |
| fill | `idle --keep --minutes 1` in a loop until a create is refused, then `hostbox rm` of each | 1 min each |

## Ubuntu 24.04 in a Lima virtual machine, Docker

The host was a Lima virtual machine made for these runs, `limactl create --plain --vm-type vz --cpus 4 --memory 8 --disk 25 template:ubuntu-24.04`, on an arm64 Mac: kernel 6.8.0-142, 4 vCPUs, 7,922 MiB of `MemTotal`, no swap, and Ubuntu's `docker.io` 29.1.3. hostbox 0.1.0 was built in it from the 2026-12-10 source, and for the runs that open heavy pages, in a virtual machine made the same way, from the 2026-12-10 source, and installed with `--runtime docker`: a pool of 10 slots, 5,376 MiB, and 24 vCPUs on 3 CPUs. `desktop` was built with `sudo hostbox template build desktop`, version e5bcf315340c, and 2487cfda92ab for the heavy pages' runs; a desktop machine gets 2 vCPUs and 2048 MiB. The Mac ran other work, at a load average of 5 to 55 over the runs and about 20 at the end of the heavy pages' runs, and a guest under Apple's hypervisor sees no steal time, so the CPU figures are those of a busy host; memory is not shared that way.

Memory at rest is the median of the window's samples, peak is `memory.peak` since the create, CPU is seconds of CPU a minute over the window, of the machine's cgroup, of `hostboxd`, and of the engine, `dockerd` and `containerd` together. Memory is in MiB.

| Run | Limit | At rest | anon | file | shmem | Peak | PSS | Renderers, PSS | CPU | `hostboxd` | Engine | Viewer MB/s |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| idle | 2048 | 632 | 163 | 449 | 14 | 634 | 474 | 3, 119 | 0.21 | 0.42 | 0.91 | |
| idle-b | 2048 | 632 | 162 | 449 | 14 | 633 | 473 | 3, 119 | 0.24 | 0.44 | 1.57 | |
| idle-watch | 2048 | 639 | 168 | 452 | 14 | 642 | 480 | 3, 118 | 0.33 | 0.65 | 1.23 | 0.0 |
| plain | 2048 | 661 | 177 | 464 | 21 | 663 | 499 | 3, 129 | 0.25 | 0.46 | 0.97 | |
| tabs-5 | 2048 | 1301 | 634 | 635 | 164 | 1494 | 1102 | 7, 722 | 0.42 | 0.31 | 1.22 | |
| tabs-5-b | 2048 | 1309 | 649 | 636 | 164 | 1495 | 1102 | 7, 722 | 0.51 | 0.32 | 1.07 | |
| tabs-10 | 2048 | 1703 | 1092 | 565 | 290 | 2048 | 1615 | 12, 1280 | 0.55 | 0.30 | 0.81 | |
| anim | 2048 | 712 | 218 | 473 | 26 | 781 | 551 | 3, 176 | 14.03 | 0.33 | 0.97 | |
| anim-watch | 2048 | 724 | 228 | 476 | 29 | 777 | 567 | 3, 180 | 15.24 | 7.45 | 2.73 | 19.6 |
| loop | 2048 | 709 | 210 | 476 | 28 | 732 | 545 | 3, 154 | 19.60 | 1.80 | 10.48 | |

- **At rest** a desktop with its blank tab holds 632 MiB, but 449 MiB of that is the pages of Chromium and the other files it read, which the kernel takes back under pressure. What it must keep is about 180 MiB: 163 MiB of anon and 14 of shmem. Its processes hold 474 MiB of PSS, of which Chromium's are 433. It uses 0.2 seconds of CPU a minute.
- **Pages.** The ordinary page added 14 MiB of anon. Each heavy page added 93 to 97 MiB of anon and 28 to 30 MiB of shmem, about the size of its six canvases' pixels, and 107 to 135 MiB at rest: five held 1301 and 1309 MiB and peaked at 1494 and 1495, and ten held 1703 and reached the limit, 2048, where the kernel took back file pages, down to 565 MiB, and killed nothing. Five tabs at rest used 0.4 to 0.5 seconds of CPU a minute.
- **Busy.** The animation used 14 seconds of CPU a minute, and the agent's loop 20, with a round of five calls taking 0.34 s at the median and 0.63 at the 95th percentile over 299 rounds. Each of the loop's calls is an exec into the guest: the engine used 10.5 seconds of CPU a minute, against about 1 at rest, and `hostboxd` 1.8, so the host spent about half again what the machine did. Neither held more than 725 MiB at rest.
- **Watching.** A viewer of a still screen read its first frame, 4 MB, and nothing after: it added 0.1 seconds of CPU a minute to the machine and 0.2 to `hostboxd`. A viewer of the animation read 19.6 MB a second of raw pixels, about five frames, and cost `hostboxd` 7.1 seconds of CPU a minute more and the engine 1.8 more; the machine's own CPU and memory barely moved. The viewer asks only for raw and copied rectangles, so a moving screen costs about 20 MB a second on any link to the person watching.

## Smaller machines

| Run | Limit | At rest | anon | file | shmem | Peak | PSS | CPU | `oom_kill` | Tabs after |
|---|---|---|---|---|---|---|---|---|---|---|
| small-512-tabs-1 | 512 | 483 | 274 | 188 | 63 | 512 | 446 | 0.35 | 0 | 1 |
| small-768-tabs-1 | 768 | 716 | 275 | 420 | 86 | 768 | 665 | 0.23 | 0 | 1 |
| small-1024-tabs-1 | 1024 | 792 | 274 | 497 | 63 | 842 | 644 | 0.31 | 0 | 1 |
| small-1536-tabs-1 | 1536 | 792 | 274 | 497 | 63 | 842 | 643 | 0.38 | 0 | 1 |
| small-512-tabs-5 | 512 | | | | | | | | 1 | killed as the tabs opened |
| small-768-tabs-5 | 768 | 717 | 455 | 228 | 113 | 768 | 673 | 0.69 | 2 | 5 |
| small-1024-tabs-5 | 1024 | 846 | 541 | 267 | 115 | 1024 | 768 | 0.61 | 1 | none |
| small-1280-tabs-5 | 1280 | 1091 | 648 | 411 | 163 | 1280 | 1048 | 0.69 | 0 | 5 |
| small-1536-tabs-5 | 1536 | 1296 | 634 | 617 | 163 | 1488 | 1102 | 0.35 | 0 | 5 |
| small-768-tabs-10 | 768 | | | | | | | | 3 | killed as the tabs opened |
| small-1024-tabs-10 | 1024 | | | | | | | | 3 | killed as the tabs opened |
| small-1536-tabs-10 | 1536 | 1344 | 921 | 393 | 216 | 1536 | 1240 | 1.25 | 2 | none |
| small-1792-tabs-10 | 1792 | 1465 | 1010 | 389 | 241 | 1792 | 1349 | 0.57 | 1 | none |

One heavy tab worked in 512 MiB, five in 1280, and ten only in the template's 2048, with no process killed: in each the kernel took back the files' pages until the cgroup sat at its limit, and the tabs at rest still used under a second of CPU a minute. What a page costs to load and to act on in that much memory is not measured here. Below that, five tabs in 512, 768, or 1024 MiB and ten in 768 to 1792, the cgroup's OOM killer killed 1 to 3 of Chromium's renderers, each with 136 to 165 MiB of anon and `oom_score_adj` 500, `Killed process ... (chromium)` in the kernel's log; the browser process, `Xvnc`, and Openbox lived. Where a renderer died as the tabs opened, `browser_tab` answered `409 operation_conflict`, `hostbox-desktop browser tab ended with 1; hostboxd's log has more`, and the run had no window; where one died later, `browser_snapshot` after the window answered after 20 s with the same code and `browser snapshot`, but for five tabs in 768 MiB, where it answered and listed all five. Nothing the agent was told named memory.

## How many idle desktops the pool admits

The pool admits a machine by its limit plus Docker's `overhead_mib` of 7, not by what it uses, as [ops](/hostbox/spec/ops/#the-pool) says. A create past it with `failFast` was `503 no_capacity`, which in the build these runs used said `no slot is free now`, though 8 of the pool's 10 slots were free at 2048 MiB and 5 at 1024: memory bound, which the message names as [the API](/hostbox/spec/api/#http-error-codes) says.

| Run | Limit | Admitted | Reserved | Refused at | `MemAvailable` before, after | Each, at rest |
|---|---|---|---|---|---|---|
| fill-1 to fill-3 | 2048 | 2 | 4,110 of 5,376 MiB | the third | 7,432, 7,036 MiB | 613, then 266 |
| fill-1024-1 to fill-1024-6 | 1024 | 5 | 5,155 of 5,376 MiB | the sixth | 7,446, 6,437 MiB | 612, then 264 to 266 |

Each idle desktop took 198 to 202 MiB of the host's `MemAvailable`, against the 2,055 or 1,031 MiB it reserved. Every desktop after the first is charged about 85 MiB of file pages rather than 430, since the first was charged for the pages they share. By what they used, this pool's memory would hold about 26 idle desktops; it admits 2 at the template's 2048 MiB, which ten heavy tabs fill, would admit 4 by the same rule at 1280 MiB, which holds five, and admits 5 at 1024 MiB, which holds one.

## Idle, watched, stopped, and suspended, on Docker and on Firecracker

The host was a Lima virtual machine made as above with `--nested-virt` added, on 2026-12-10: kernel 6.8.0-142, 4 vCPUs, 7,922 MiB, no swap, `docker.io` 29.1.3. hostbox 0.1.0 was built in it from the 2026-12-10 source, with the guest kernel 6.1.188 it built and Firecracker v1.17.0, installed with `--runtime docker --dedicated`, then purged and installed with `--runtime firecracker --dedicated`, and `desktop` built on each. On Firecracker a desktop is a microVM of 2048 MiB and 2 vCPUs under nested KVM, its memory on transparent huge pages. Each run is `plain`, a static page in the one tab and nothing acting on it; on Firecracker it waited 180 s rather than 60, since Chromium works on for minutes after its first frame there. The VM's load average was under 1.5 at each start, the Mac's about 8.

CPU is seconds a minute of the machine's cgroup, of `hostboxd`, and of the engine, which on the Firecracker install ran only for template builds. Network and viewer are bytes a minute; disk is MB the machine's disk, a 1 GiB one, and memory image took.

| Run | At rest | anon | file | shmem | PSS | CPU | `hostboxd` | Engine | Network | Viewer | Disk |
|---|---|---|---|---|---|---|---|---|---|---|---|
| docker/plain | 663 | 178 | 464 | 21 | 501 | 0.18 | 0.20 | 0.66 | 0 | | 8.5 |
| docker/plain-b | 662 | 177 | 464 | 21 | 500 | 0.24 | 0.27 | 0.70 | 0 | | 8.5 |
| docker/plain-allow | 662 | 178 | 464 | 21 | 500 | 0.22 | 0.25 | 0.68 | 1,105 | | 8.5 |
| docker/plain-watch | 670 | 184 | 464 | 21 | 508 | 0.17 | 0.20 | 0.75 | 0 | 0 | 8.5 |
| docker/plain-watch-poll | 669 | 183 | 465 | 21 | 506 | 0.26 | 0.35 | 0.91 | 0 | 0 | 8.5 |
| docker/bare | 415 | 1 | 408 | 0 | 3 | 0.05 | 0.20 | 0.61 | 0 | | 8.3 |
| docker/stopped | | | | | | | 0.21 | 0.69 | | | 4.2 |
| firecracker/plain | 1308 | 790 | 514 | 0 | 793 | 0.89 | 0.27 | 0.10 | 0 | | 13.4 |
| firecracker/plain-b | 1322 | 802 | 516 | 0 | 805 | 0.84 | 0.24 | 0.09 | 0 | | 13.2 |
| firecracker/plain-allow | 1319 | 799 | 516 | 0 | 801 | 0.79 | 0.38 | 0.09 | 84 | | 13.2 |
| firecracker/plain-watch | 1322 | 800 | 517 | 0 | 803 | 0.68 | 0.19 | 0.08 | 0 | 0 | 13.1 |
| firecracker/plain-watch-poll | 1317 | 798 | 515 | 0 | 805 | 1.74 | 0.38 | 0.10 | 0 | 0 | 13.4 |
| firecracker/bare | 1181 | 698 | 480 | 0 | 700 | 0.12 | 0.20 | 0.08 | 0 | | 10.5 |
| firecracker/stopped | | | | | | | 0.21 | 0.09 | | | 12.3 |
| firecracker/suspended | | | | | | | 0.21 | 0.08 | | | 2,159 |

- **Idle on Docker** a desktop on a static page used 0.17 to 0.24 seconds of CPU a minute, and its cgroup held 662 to 670 MiB, of which it must keep about 200, its anon and shmem. With its screen stopped it used 0.05 and held 1 MiB of anon beside the files' pages.
- **Idle on Firecracker** the same desktop used 0.79 to 0.89 seconds a minute, about four times Docker's, and the microVM with its screen stopped 0.12. The guest itself was busy for about as long as on Docker: in three windows of 50 s, its `/proc/stat` counted 9 to 13 ticks of 10 ms, 0.11 to 0.16 seconds a minute, while its cgroup on the host used 0.54 to 0.66 s a window, 0.64 to 0.79 a minute, and its timer took 53 to 55 interrupts a second. That the rest is those wakes of a vCPU through two hypervisors, about 0.2 ms each, is inferred from these counts, not measured: nothing here timed a wake. The host's `AnonHugePages` was 790 MiB, so the guest's memory was on huge pages. The cgroup held 1308 to 1322 MiB: 790 to 802 of anon, the guest memory the microVM has touched, which the host does not get back while it runs, and 514 of file, the pages of the root and the disk Firecracker read, which the kernel takes back. A screen stopped in a running microVM leaves its 698 MiB of anon: the guest frees the memory, and nothing tells the host.
- **Network.** With egress `none` a machine has no interface but loopback, and the count is 0. With `allowlist` and one host the idle desktop's interface moved 1,105 bytes a minute on Docker and 84 on Firecracker, a few packets a minute; on Firecracker the count sums the microVM's tap and the veth it is forwarded to, so a packet that crosses both counts twice. The proxy's log, read once on Firecracker, listed no connection.
- **Watched.** A viewer that asks as the page does read 4,096,232 bytes in its first 10 s, the first frame of 4,096,016 bytes of raw and 216 more, and nothing in the 5 minutes after, on either runtime, and added no CPU: the machine used 0.17 and 0.68 seconds a minute, no more than idle, and `hostboxd` 0.20 and 0.19. A viewer that asks every 100 ms whether or not the last ask was answered, as `plain-watch-poll`'s did, cost the microVM 1.74 seconds a minute, 0.85 more than idle, since each ask wakes the guest, and Docker 0.08 more; the viewer page does not ask that way. These runs were made by a viewer that asked again once any bytes of an update had come, before the whole of it; on a still screen only the first frame spans many messages, so that could add asks in the first seconds and none in the 5 minutes measured.
- **Stopped and suspended.** A stopped machine has no process: `hostboxd` used 0.21 seconds a minute with it stopped, as with it running, which is `hostboxd`'s own floor. A suspended microVM has no process either and gave back its memory, `MemAvailable` within 10 MiB of before, and its memory image took 2,159 MB of disk against 12 to 13 MB stopped, every page of the guest's 2048 MiB in the release these runs used; an image holds only the blocks the guest wrote, as [resumed](/hostbox/perf/desktop-cost/#ubuntu-2404-in-a-lima-virtual-machine-firecracker-resumed) measures.

Not covered here: a host that is not itself a virtual machine, where a wake of a microVM's vCPU should cost far less; real sites; the time to load and act on a page in a machine near its limit; and video.

## Ubuntu 24.04 in a Lima virtual machine, Firecracker, resumed

The host was made as above with `--nested-virt`, and hostbox 0.1.0 built in it with Firecracker v1.17.0 and the guest kernel 6.1.188, installed with `--runtime firecracker --dedicated`, `desktop` built on it. The runs are `resumed-after-*`, and `resumed-before-*` the same with a runtime that keeps the whole image swapped into the install. Each held its tmpfs file's hash through both resumes.

| | Image on disk | Suspend | Resume | First `browser_snapshot` |
|---|---|---|---|---|
| Holes punched | 765 to 773 MiB | 1.28 to 8.01 s | 0.83 to 1.20 s | 1.22 to 2.41 s |
| Whole image | 2048 MiB | 1.27 to 11.07 s | 0.67 to 1.14 s | 1.03 to 1.52 s |

Further runs, read from a driver's log and not committed as run files: sixteen more suspends a side, in turns and half of them with the page cache dropped before the resume, held 763 to 774 MiB against 2048, and the hash each time. With the Mac at a load average under 2 their median suspend was 2.11 s against 1.57, and their median resume 0.89 s against 1.10, the resumes from a dropped cache 0.72 to 1.13 s against 1.12 to 2.51; at a load of 33 to 40 the times spread too far to compare. On a copy of one image the punch pass took 0.30 s with the file in the page cache and 0.85 s without, and the write back of a resume, five times each in turns, took a median 0.63 s with its holes written as zeros, 1.13 s with them read, and 1.26 s for the whole image. Blocks of 64 KiB would have kept 736 MiB and of 2 MiB 778, against 713 at 4 KiB.

## Memory a microVM gives back

The host was a Lima virtual machine made for these runs as above with `--nested-virt`, on 2026-12-11: kernel 6.8.0-142, 4 vCPUs, 7,922 MiB, no swap, the host's transparent huge pages at `madvise`. hostbox 0.1.0 was built in it from the 2026-12-11 source with Firecracker v1.17.0 and the guest kernel 6.1.188 it built, whose configuration has `CONFIG_VIRTIO_BALLOON` and `CONFIG_PAGE_REPORTING`, installed with `--runtime firecracker --dedicated`, and `desktop` built on it. Each arm was swapped into the installed package between runs, with `hostboxd` restarted: `off` is the release as built, with no balloon; `reporting` adds the balloon [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) describes, never inflated, with free page reporting; `compaction` adds `compaction_proactiveness` 100 in the guest, set either by `sysctl.vm.compaction_proactiveness=100` on the kernel command line or, in `compaction-agent`, by an agent that writes it, put into copies of the `base` and `desktop` roots with `debugfs`.

**A stopped desktop.** A `desktop` machine, 2048 MiB and 2 vCPUs, opened five heavy pages one a tab, answered `browser_snapshot`, waited 30 s, and stopped its screen; its microVM's cgroup was read every second for 120 s. It was then suspended and resumed, its screen started again with the tabs Chromium restored, stopped again, and read for 120 s more. Memory is in MiB; given back is the fall in anon, and settled is the second after which it fell no more.

| Run | anon at the stop | after 120 s | given back | settled | Free blocks of 2 MiB or more in the guest | Image on disk | Suspend | Resume | anon after the resume | after the second stop |
|---|---|---|---|---|---|---|---|---|---|---|
| freed-off-1 | 1652 | 1652 | 0 | | | 1529 | 1.32 s | 0.73 s | 2048 | 2048 |
| freed-off-2 | 1634 | 1634 | 0 | | 784 | 1500 | 2.15 s | 0.72 s | 2048 | 2048 |
| freed-reporting-1 | 1642 | 1262 | 380 | 4 s | | 1172 | 1.78 s | 0.66 s | 2048 | 1997 |
| freed-reporting-2 | 1590 | 1240 | 350 | 4 s | 808 | 1153 | 2.35 s | 0.65 s | 2048 | 2017 |
| stopped-reporting | 1606 | 1256 | 350 | 4 s | 790 | | | | | |
| stopped-compaction-cmdline | 1628 | 672 | 956 | 10 s | 1376 | | | | | |
| freed-compaction-cmdline-3 | 1638 | 702 | 936 | 8 s | 1344 | 644 | 2.39 s | 0.89 s | 2048 | 1765 |
| freed-compaction-agent-4 | 1628 | 764 | 864 | 8 s | 1284 | 698 | 2.55 s | 1.00 s | 2048 | 1853 |

- **Without the balloon** the host kept every page the guest had touched: the guest's `MemFree` went from about 480 MiB to about 1,460 MiB at the stop, and the cgroup's anon did not move in 120 s.
- **Reporting alone** gave back 350 to 380 MiB within 4 s, which is what the guest's free blocks of 2 MiB or more gained: of its 1,460 MiB free, 784 to 808 MiB was in such blocks and the rest in smaller ones, among the 457 MiB of page cache the guest kept. A guest reports only blocks of its pageblock order, 2 MiB: Linux 6.1 sets the order as the driver registers, so `page_reporting.page_reporting_order=0` on the command line changed nothing (`stopped-reporting-order0`, 270 MiB).
- **With compaction** the guest's kernel moved its pages until 1284 to 1376 MiB of its free memory was in such blocks, and the host got back 864 to 956 MiB within 8 to 10 s, leaving 672 to 764 MiB: what the guest still used, its kernel, its page cache, and 90 to 170 MiB free in smaller blocks. Without it the default proactiveness, 20, never started a compaction: `compact_migrate_scanned` stayed 0.
- **Huge pages.** In every run the VMM's `AnonHugePages` equalled its anon before and after, so no reported block split a huge page.
- **Suspend and resume.** An image holds the blocks given back as holes: 644 to 698 MiB with compaction, 1153 to 1172 with reporting alone, against 1500 to 1529. A resume on the `File` backend, as these were, made all 2048 MiB resident in every arm, on 4 KiB pages, since it writes every page back. The guest still holds its free blocks marked as reported then, so after the second stop it gave back only what it had freed since the resume, 31 to 51 MiB with reporting alone and 196 to 284 with compaction.
- **Idle.** A desktop on a static page with reporting and compaction on the command line used 0.92 seconds of CPU a minute over 5 minutes, at rest 1305 MiB with 786 of anon, against 1314 and 792 for `off`, whose run used 1.81 seconds a minute while `hostboxd` itself used twice its usual CPU, so the host was busier then. Neither shows a cost of the balloon at rest.

**A small machine.** A `base` machine, 512 MiB and 1 vCPU, was created with egress `none`, timed from the create to the end of its first `exec true`, and then ran one exec of Python that five times allocated 256 MiB, wrote a byte to each 4 KiB page, hashed it with SHA-256, freed it, and slept 3 s, timing the writes and the hash apart. `boot-a.jsonl` and `boot-b.jsonl` took one machine an arm in turn, 12 turns each, with the page cache kept warm; `exec-*` six in a row an arm, the first after a drop of the page cache. Times are p50 and the range, in ms; boot is the runtime's `boot` step.

| Set | Arm | Runs | Create to first exec | Boot | Writes, first round | Writes, later rounds | Hash | anon after |
|---|---|---|---|---|---|---|---|---|
| boot-a | off | 12 | 152 (138 to 201) | 81 (76 to 117) | 110 | 33 (28 to 126) | 92 | 322 |
| boot-a | reporting | 12 | 160 (145 to 208) | 87 (80 to 117) | 114 | 119 (103 to 140) | 91 | 78 |
| boot-a | compaction, command line | 12 | 184 (164 to 202) | 116 (95 to 126) | 114 | 119 (101 to 143) | 91 | 78 |
| boot-b | off | 12 | 151 (135 to 199) | 80 (73 to 97) | 108 | 51 (26 to 126) | 91 | 322 |
| boot-b | reporting | 12 | 148 (138 to 182) | 80 (78 to 104) | 106 | 133 (107 to 144) | 85 | 78 |
| boot-b | compaction, agent | 12 | 153 (143 to 169) | 84 (79 to 91) | 108 | 134 (105 to 142) | 87 | 78 |
| exec | off | 18 | 141 (129 to 207) | | 104 | 57 (27 to 144) | 88 | 322 |
| exec | reporting | 12 | 150 (136 to 179) | | 106 | 122 (102 to 186) | 86 | 78 to 84 |
| exec | compaction, command line | 6 | 160 (147 to 232) | | 103 | 118 (102 to 145) | 84 | 78 to 82 |

- **Memory.** After the task the host held 322 MiB of the machine's memory without the balloon and 78 to 84 MiB with it, all on huge pages either way.
- **The cost.** Memory the guest freed more than 2 s before is given back, so touching it again faults on the host again: the later rounds' writes to 256 MiB took 119 to 134 ms at p50 with the balloon, as long as the first round's, against 33 to 57 without, where they reuse memory the host still backs. That is about 0.3 s a GiB touched again, on this nested host. The hash, CPU alone, did not change.
- **Boot.** The balloon added nothing measured to a boot in turns, 80 against 80 ms at p50, and an agent that sets the compaction 84. Any `sysctl.` argument on the kernel command line added about 10 ms to the boot step, two boots each with `sysctl.vm.swappiness=60` taking 95 and 98 ms against 84 and 87 without, and the compaction set there took 116 ms at p50 in turns, though the guest's counters showed no compaction at boot, so hostbox sets it from the agent.

## A resumed microVM

The host was a Lima virtual machine made for these runs as above with `--nested-virt`, on 2026-12-12: kernel 6.8.0-142, 4 vCPUs, 7,922 MiB, no swap, the host's transparent huge pages at `madvise`, and `/dev/userfaultfd`. hostbox 0.1.0 was built in it from the 2026-12-12 source with Firecracker v1.17.0 and the guest kernel 6.1.188 it built, installed with `--runtime firecracker --dedicated`, and `desktop` built on it; the virtual machine was booted again before the runs, so each started with 3 to 6 GiB in free 2 MiB blocks. Each arm was swapped into the installed package before its round, with `hostboxd` restarted, on a Mac with a load average of 2 to 4: `file` and `holes` in turns, and the five `filled` rounds after them, alone, on the virtual machine booted again: `file` is the release as built, which resumes on Firecracker's `File` backend and writes the image back onto its private mapping, holes as zeros; `holes` is the same writing back only the image's data, so its holes stay on the file; `filled` is the `Uffd` backend [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) describes. `resume.py` made each round: a `desktop` machine of 2048 MiB and 2 vCPUs, two heavy pages one a tab, a 64 MiB file of random bytes in `/dev/shm` and its hash, 60 s of rest, a suspend, a resume, a first `exec`, a `browser_snapshot` and a second if the first was refused, the file hashed again, 256 MiB written to `/dev/shm` and hashed, 2 minutes from the resume, then a second suspend and resume and a stop at once. Memory is the VMM's `Anonymous` and `AnonHugePages` in its `smaps_rollup`, in MiB; times are the range and the median.

| Arm | Runs | anon before the suspend | after the resume, on huge pages | 2 min later, on huge pages | Resume to the first `exec` | First `browser_snapshot` | Hash of the 64 MiB file | 256 MiB written and hashed | Stop just after a resume |
|---|---|---|---|---|---|---|---|---|---|
| file | 6 | 1122 to 1144 | 2048, 0 | 1782 to 2032, 0, 5 runs | 0.65 to 1.35 s (0.94) | refused at 21.9 to 28.1 s, and again at 27.2 to 29.8 s | 14.1 to 19.4 s (18.9) | 24.0 to 82.9 s (62.0) | 40.7 to 67.1 s (62.3), 5 runs |
| holes | 7 | 1118 to 1162 | 1047 to 1087, 0 | 1341 to 1411, 0, 5 runs | 0.49 to 0.74 s (0.53) | refused at 22.4 to 26.3 s, and again at 27.9 to 29.2 s | 10.0 to 23.0 s (17.9) | 44.8 to 84.6 s (64.9), 6 runs | 57.7 to 64.7 s (60.2), 5 runs |
| filled | 5 | 1120 to 1172 | 1117 to 1167, all but 1 MiB | 1230 to 1258, all | 0.21 to 0.24 s (0.23) | 1.41 to 1.62 s (1.47) | 0.07 to 0.08 s (0.07) | 0.24 to 0.26 s (0.25) | 0.74 to 1.17 s (0.81) |

- **Memory.** A resume on the `File` backend that writes every page back made all 2048 MiB resident on 4 KiB pages; writing back the data alone left the VMM holding what the image holds, 1047 to 1087 MiB, still on 4 KiB pages, and the guest's next allocations fell on the file's holes. On the `Uffd` backend the VMM held within 5 MiB of what it held before the suspend, all of it but one 2 MiB block on huge pages: the pages its load touched, served one at a time, keep their block on 4 KiB pages. The image on disk held 1047 to 1098 MiB of the 2048 in every arm. A huge page cannot come to a `File` resume afterwards: `collapse.py` on the same kernel wrote every page of 64 MiB of a private file mapping `madvise`d with `MADV_HUGEPAGE` and got 0 KiB of `AnonHugePages`, and `MADV_COLLAPSE` there failed with `EINVAL`, where the same on anonymous memory collapsed all 64 MiB.
- **Speed.** On 4 KiB pages the guest crawled for minutes after the resume: both `browser_snapshot` calls in every run were refused at the browser broker's 20 s deadline, hashing a file already in memory took 10 to 23 s, and a stop just after a second resume took 41 to 67 s. On huge pages the same steps took 1.4 to 1.6 s, 0.07 to 0.08 s, and 0.7 to 1.2 s, as after a boot. The resume itself, which on the `Uffd` backend also reads the image's data and writes it into the VMM with the VMM frozen, took 0.21 to 0.24 s to its first `exec`, against 0.49 to 1.35 s for the arms that write back onto the file's mapping.
- **Each file's hash** after the resume matched its hash before the suspend in every run. `file-3`, `holes-1`, and `holes-2` end early, on an error of the driver's own that each records in `errors`, fixed before the runs after them; every run that reached a second resume made it.
- **With the host short of huge pages.** These two ran with a handler that did not yet freeze the VMM while writing its memory or check the descriptor it was sent. `filled-cache-1` ran with about 5.2 GB of the VM's memory in page cache and 2,224 MiB in free 2 MiB blocks, and got the same: 1124 of 1125 MiB on huge pages, its first `exec` 0.22 s after the resume was asked. `filled-short-1` ran with a 4.6 GB file in page cache and 1,370 MiB in free blocks, less than the machine's 2048: the resume made room as a boot does, reclaiming 814 MiB to leave 2,056 MiB in free blocks, and the guest had 1114 of 1115 MiB on huge pages, its first `exec` 0.43 s after the resume was asked.
