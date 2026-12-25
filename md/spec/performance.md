# Performance

The bar is performance within seconds even on one machine, with scale benchmarks to show it. This page turns that into numbers, says where each number comes from, and specifies how hostbox measures itself and how a pull request is stopped when it makes things slower.

Every number here is one of three kinds. **Measured** names the host it ran on. **Cited** names its source. **Guess** is a number nobody has measured, with what replaces it.

The headline measure is **create to first exec**. It starts when the client sends `POST /v1/machines` and ends when the client has the output of the first command it ran in the new machine. It includes the API, the database, the disk, the start, the ready check, and one exec. A boot time that stops at `/sbin/init` leaves most of that out.

hostbox's own numbers, each with its host and a verdict against the bars below, are in [`docs/perf/`](/hostbox/perf/).

## The floor, measured

Raw Docker on a Mac, through the Engine API on its Unix socket, with no hostbox code and no `docker` command in the path.

| Measure | Result | Run |
|---|---|---|
| Create to first exec, one at a time | p50 185 ms, p95 260 ms | `n = 20` |
| The same, measured again | p50 170 ms, p95 617 ms | `n = 20`, one run |
| Start to first exec | p50 125 ms, p95 147 ms | `n = 20` |
| Stop | p50 65 ms, p95 85 ms | `n = 20` |
| Remove | p50 70 ms, p95 221 ms | `n = 20`, one run |
| Exec round trip of `true` in a running container | p50 19 ms, p95 25 ms | `n = 50`, one run |
| 8 creates at once, each create, exec, remove | 7.0 per second. Create to first exec p50 630 ms | One run, 0 errors |
| 16 creates at once | 7.0 per second. Create to first exec p50 1,715 ms | One run, 0 errors |
| A 3-row SQLite transaction, WAL | p50 25 µs with `synchronous=NORMAL`, 58 µs with `FULL` | `n = 2000`, one run |

Two things follow.

The engine is the limiter for creates per second, and hostbox is not yet in the picture. Doubling the concurrent creates from 8 to 16 left throughput at 7.0 per second and more than doubled the latency. Something in the engine or its VM handles creates one after another. Which part was not profiled, so the limiter is located and not explained.

SQLite is not the limiter on this host. A create that needs 5 transactions (a guess) spends about 0.3 ms in commits against 170 ms in the engine. That figure does not carry to Linux: macOS does not force data to the drive on `fsync`, so `FULL` on the Mac costs less than it will on a real disk.

## Guest memory on a nested host

A microVM's memory is anonymous memory the host maps in pages, and on a nested host the first touch of each 4 KiB page costs 150 to 320 µs, against under 1 µs outside a guest. A guest that touches much memory crawls on 4 KiB pages, and a boot pays the same on every page it touches. Each boot asks for transparent huge pages for the guest's memory, as [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) says. Measured on arm64, nested KVM under Apple's hypervisor, Ubuntu 24.04 with kernel 6.8 and the host's transparent huge pages at `madvise`, Firecracker v1.17.0, a 1-vCPU machine; the build is a cold `go build`, with an empty cache, of a hello world that imports `net/http`, in 1024 MiB:

| Guest memory | Cold build, wall | Create to first exec of `base`, 512 MiB | The create's `boot` step |
|---|---|---|---|
| 4 KiB pages | 135 to 485 s | 1.57 to 1.74 s | 945 to 1,088 ms |
| Transparent huge pages, through hostbox | 15.6 s | 0.40 to 0.41 s | 82 to 87 ms |
| 2 MiB hugetlbfs pages, reserved | 13.7 to 15.4 s | 0.42 to 0.44 s | 86 to 87 ms |
| 4 KiB pages, the host's transparent huge pages at `always` | 47.6 s | | |
| A container on the same host, 1 CPU | 13.1 s | | |

These are measurements, not targets. The create to first exec column is timed around a `hostbox create` and a `hostbox exec` command, each a process of its own; through the API, `hostbox bench` measured 131 ms at p50 on transparent huge pages, split by step and with the guest kernel's launch traced in [`docs/perf/`](/hostbox/perf/#firecracker-nested). A machine resumed from a suspend is on 4 KiB pages, as [after a resume](/hostbox/spec/performance/#after-a-resume) measures. A host that is not nested, and amd64, are not measured; there the cost of 4 KiB pages is expected to be a few percent.

Whether a boot gets huge pages depends on the free 2 MiB blocks the host has as the guest first touches its memory. On the same Lima VM, 4 CPUs and 7.7 GiB, a program that maps 2048 MiB, `madvise`s it as Firecracker does, and writes one byte per 4 KiB page got all of it on huge pages with 4.6 GiB free. After a 6 GiB file was read, with 90 to 300 MiB free and no free block of 2 MiB, it got 1044 to 1694 MiB, the same with the host's `defrag` at `madvise` or `always`: each fault reclaimed a little, and its compaction failed in 9 of 10 tries. Once a walk of a folder of many small files had also put 1.4 GiB of slab between the file's pages, it got 56 to 150 MiB. `compact_memory` alone changed nothing, since there was almost no free memory to move pages into. A reclaim of 2.2 GiB through the root cgroup's `memory.reclaim` took 0.08 to 0.24 s, and the program then got all 2048 MiB after the file, but 608 to 868 MiB after the walk, and 680 MiB with `compact_memory` after the reclaim: slab pages cannot be moved. A reclaim of 4.4 GiB there, in 0.42 s, gave it all 2048 MiB. So a boot reclaims in two rounds, as [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) says. A machine that ran `exec true` in a loop through the API took 3.7 to 5.2 ms per exec during a boot's reclaim of 2038 MiB in 0.30 s, against 6.4 ms at p50 over the 20 s around it, and up to 358 ms as the new guest booted after it.

The cold build above, in a `dev` machine of 1024 MiB with one vCPU, on the same VM with a load average of about 2 and the Mac's about 4, after a 6 GiB file was read and a folder of many small files walked before each create: with the reclaim turned off, 430 s, 10 of 504 MiB on huge pages; with one round, 334 s, 84 of 486 MiB; as `hostboxd` makes it, started 5 minutes after the second of two desktops whose two rounds had asked 7038 MiB, so the 10-minute budget, the VM's `MemTotal` of 7922 MiB, let it ask 884 MiB in one round: 222 s, 152 of 495 MiB. On this host, with the cache filled again before every boot, the budget lets two such boots of 2048 MiB make both rounds in 10 minutes, and a boot after them goes on with what is left or with none.

### After a resume

A machine resumed on the `File` backend, on a host with no `/dev/userfaultfd`, is on 4 KiB pages, as [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) says, and on a nested host it crawls on each page the guest touches first after the resume. Measured on the arm64 host above, through an install from a release, in a Lima VM of 4 CPUs and 8 GiB; a `desktop` machine of 2048 MiB and 2 vCPUs with egress `none`, its browser on a page of 400 paragraphs each with a link and a button, served in the guest; three runs a row, the two rows in turns, on a Mac with a load average of 17 to 33. The touch is `dd` of 128 MiB from `/dev/zero` to `/dev/null` in the guest 30 s after the resume; the stop is asked as soon as the resume ends.

| Restored memory | Resume to running | First `browser_snapshot` | Second | Touch of 128 MiB | Stop |
|---|---|---|---|---|---|
| The image's pages, as the load maps them | 0.26 to 0.38 s | 13.3 to 24.7 s | 5.2 to 8.7 s, and one refused at 29.7 s | 3.3 to 10.7 s | 38.8 to 66.1 s |
| Written back, as a resume on `File` does | 0.63 to 2.93 s | 5.2 to 8.2 s | 5.0 to 9.3 s | 1.5 to 3.0 s | 14.6 to 27.5 s |

After a stop and a start, on huge pages, `browser_snapshot` took 0.38 to 0.80 s, and in one run 3.2 and 1.7 s. Three more runs with the memory written back, not in turns, took 6.3 to 7.2 s for the first snapshot and 28.5 to 46.7 s for the stop. The write back of 2048 MiB took 0.53 to 0.57 s with the Mac's load lower, when the stop took 12.3 to 12.9 s against 31.4 to 37.2 s without it. With that lower load, other ways to warm the memory changed nothing: with the image's page cache dropped before the resume the first snapshot took 16.2 to 19.0 s, and 19.5 to 20.3 s with `POSIX_FADV_WILLNEED` on the image before the load; reading the mappings through `/proc/<pid>/mem` without the write back mapped 1.7 GiB in 0.15 s and the first snapshot took 17.5 to 28.3 s, against 18.1 to 24.3 s with neither. What costs is the guest's own fault on each 4 KiB page, not the host's fault behind it or the disk.

Where a stop just after a resume goes, measured on a fresh Lima VM of 4 CPUs and 8 GiB, Ubuntu 24.04, through an install from a release on Firecracker, with the Mac's load at 5 to 15: the same `desktop` machine with two tabs, stopped as soon as the resume ended. All but 0.2 to 0.4 s of the stop is the template's `hostbox-desktop stop`, nearly all of it Chromium's quit, while both of the guest's CPUs stay busy. A wait in that script that ran `pgrep`, `id`, and `sleep` every 0.1 s, and `cat` and `awk` each second, forked 14 to 33 times a second and took 50 to 70 percent of one CPU: the stop took 18.0 to 27.2 s in ten runs, and 18.7 to 61.6 s, median 42.6, in seven with a `browser_snapshot` between the resume and the stop. With the wait on builtins, about one fork a second and 9 to 17 percent of a CPU, it took 10.5 to 15.3 s in eight runs, and 11.9 to 27.5 s, median 14.9, in seven with the snapshot. In three runs each of `scripts/journey.sh --browser`, whose stop also follows a snapshot, the script took 20.0 to 20.7 s with the forking wait and 18.1 to 19.6 s with the builtin one. What is left is Chromium's main process at about one CPU, its own quit on 4 KiB pages. A plain stop took 0.84 to 0.97 s with either wait. On that VM the first `browser_snapshot` after a resume took 4.5 to 5.1 s, and 5.2 to 7.8 s with four busy loops on its 4 CPUs; one past the 30 s deadline came with the Mac's load at 49 to 57, and is refused retryable, as [api](/hostbox/spec/api/#desktop) says. These runs are not committed. They predate the wait's asking `pgrep` again each second.

On the `Uffd` backend a resume fills the guest's memory itself, on huge pages, and the guest runs after it as after a boot. Measured on a fresh Lima VM of 4 CPUs and 8 GiB, Ubuntu 24.04 with Linux 6.8, through an install from a release on Firecracker, with the Mac's load at 2 to 4.5 for the `File` rows: a `desktop` machine of 2048 MiB with two tabs and a file of 64 MiB, its image holding 1047 to 1098 MiB, the two ways on `File` in turns and `Uffd` after them, as [the runs](/hostbox/perf/desktop-cost/#a-resumed-microvm) say.

| Restored memory | VMM's anonymous memory after, on huge pages | 2 min later | Resume to the first `exec` | First `browser_snapshot` | Hash of 64 MiB | 256 MiB written and hashed | Stop just after a resume |
|---|---|---|---|---|---|---|---|
| `File`, every page written back | 2048 MiB, none | 1782 to 2032 MiB, none | 0.65 to 1.35 s | refused at 21.9 to 28.1 s, every run | 14.1 to 19.4 s | 24.0 to 82.9 s | 40.7 to 67.1 s |
| `File`, its data written back | 1047 to 1087 MiB, none | 1341 to 1411 MiB, none | 0.49 to 0.74 s | refused at 22.4 to 26.3 s, every run | 10.0 to 23.0 s | 44.8 to 84.6 s | 57.7 to 64.7 s |
| `Uffd`, filled by `hostboxd` | 1117 to 1167 MiB, all but 1 MiB | 1230 to 1258 MiB, all | 0.21 to 0.24 s | 1.41 to 1.62 s | 0.07 to 0.08 s | 0.24 to 0.26 s | 0.74 to 1.17 s |

The VMM held 1118 to 1172 MiB before the suspend in every row. On `Uffd` that held when the host had 1,370 MiB in free 2 MiB blocks, less than the machine's memory: the resume made room as a boot does and the guest had 1114 of 1115 MiB on huge pages, its first `exec` 0.43 s after the resume was asked.

## The numbers to hit

These are bars: what hostbox aims at, and why. They are not the regression targets in `docs/slo.md`. Those are computed from hostbox's own runs by the rule in [ops](/hostbox/spec/ops/#how-the-numbers-are-chosen), and no target is written before it is measured. When a measured number misses a bar, the bar stays, the miss is written down with its limiter, and nobody edits the bar to fit.

All bars are p50 through the hostbox API on a quiet Linux host, with p95 at most 3 times the p50 (a guess). The host for the scale rows has 8 vCPUs and 16 GiB.

| Measure | Docker on Linux | Firecracker | Basis |
|---|---|---|---|
| Create to first exec, cold | 300 ms | 500 ms | Guess. Docker: through the API, `none` measured p50 116 ms on a quiet virtual machine and 159 to 205 ms on one whose CPUs were shared, and `allowlist` 295 and 386 to 515 ms ([where it goes](/hostbox/spec/performance/#what-gets-there)). Firecracker: measured raw at p50 223 to 380 ms on a 2-vCPU runner under nested KVM, plus the API |
| Create to first exec, warm | 100 ms | 150 ms | Guess. "Warm" is defined in [What gets there](/hostbox/spec/performance/#what-gets-there) |
| Start to first exec | 250 ms | 500 ms cold, 150 ms warm | Guess. Docker measured 125 ms raw |
| Stop, with no grace period | 150 ms | 100 ms | Guess. Docker measured 65 ms raw. A microVM stops when its process is killed |
| Exec round trip of `true` | 30 ms | 10 ms | Guess. Docker measured 19 ms raw. A microVM has no engine in the path, only a vsock connection to the guest agent |
| API overhead on create | 30 ms over the raw runtime | 30 ms | Guess. The difference between hostbox's path and the same runtime calls made directly, in one run. `hostbox bench` measured 68 ms on an Ubuntu 24.04 VM with 8 CPUs, a miss with named limiters: see [`docs/perf/`](/hostbox/perf/) |
| API overhead on exec | 5 ms over the raw runtime | 5 ms | Guess. `hostbox bench` measured 1.6 ms on an Ubuntu 24.04 VM with 8 CPUs |
| API alone, on the `fake` runtime | Create to first exec in 10 ms | | Guess. This is hostbox's own cost with no runtime under it |
| Machines created per second, 16 at once | 10 | 20 | Guess. Docker on the Mac measured 7.0, limited by the engine |
| Machines running at once, 512 MiB and 1 vCPU each | 22 | 22 | Arithmetic from every admission limit in [the pool rule](/hostbox/spec/hosts/#sizing-the-pool). Memory is the limiter: an 11,776 MiB budget, with an `overhead_mib` of 7 on Docker and 12 on Firecracker, each the most measured, Docker's in [`docs/perf/docker-density`](/hostbox/perf/docker-density/density/). 8 vCPUs give a `vcpu_budget` of 56 |
| Machines running at once, 256 MiB and 1 vCPU each | 22 | 22 | The same rule: `max_instances`, sized for 512 MiB machines, caps the count whatever their size. A Docker install on a 4 vCPU, 6 GiB virtual machine, with 7 slots and 3,840 MiB, refused the eighth 256 MiB machine with 1,792 MiB held. An idle one cost that host 7.1 to 8.2 MiB with its own, its caches dropped at every step, so memory alone would hold 125 to 145 a GiB |
| Exec p95 with the pool full | Within 2 times the p95 of one machine alone | The same | The bar for noisy neighbours. Docker on that virtual machine, on a busy Mac, with all 7 slots full: 19.4 ms idle against 17.8 alone, and an idle machine's 46.6 ms with 4 of the 7 spinning, 2.6 times, a miss there |
| Suspend, 512 MiB guest | Not supported | 2 seconds | Guess. The whole memory is written to disk. Raw on the runner's disk: p50 2.7 to 4.2 s at 105 to 212 MB/s, which misses the bar. It takes a disk near 300 MB/s, so a scale run checks it on the sized host |
| Resume to first exec, 512 MiB guest | Not supported | 300 ms | Guess. Firecracker's snapshot documentation says a load maps the memory file and reads pages on demand, so the load does not grow with the guest's memory |
| Install, script start to connect line | 180 seconds | 180 seconds | Measured on a new Ubuntu virtual machine: 120 to 152 seconds from a local tarball. See [hosts](/hostbox/spec/hosts/#proving-within-seconds) |
| Plug in, `hostbox connect` to first exec | 5 seconds | 5 seconds | The bar's own words |

The density rows count idle and lightly used machines, which is what agents leave behind most of the time. They hold because CPU is weighted and memory is hard ([D8](/hostbox/spec/decisions/)). Sharing CPUs puts the noisy-neighbour bar at risk, so the row above it stays as written and the isolation suite proves it with more spinning machines than CPUs.

A container engine that needs 170 ms to create and start a container cannot go far below that by tuning hostbox. A faster create takes a warm path.

## What gets there

Each item names the number that justifies it or the measurement that will decide it.

**Templates are on the host before any create.** The installer fetches `base`, and `hostbox template install <id>` fetches any other the release carries built, and `hostbox template build <id>` builds one from its sources, ahead of time ([hosts](/hostbox/spec/hosts/#what-the-installer-installs)). A create never pulls, fetches, or builds. A template that is not on the host is `404 not_found`.

**The runtime is called directly.** The Docker runtime talks to the Engine API on the socket and never starts the `docker` command. The Firecracker runtime talks to each microVM's API socket.

**The ready check does not sleep.** A fixed poll of 100 ms would add 50 ms to the average start, a quarter of the Docker floor. The check retries with a delay that starts at 5 ms and doubles (a guess).

**The write path is counted, not timed.** A create, an exec, and a delete each make a fixed number of transactions, commits that write, WAL frames, and runtime calls, and the gate pins them in `tests/perf/costs.toml`, see [The regression gate](/hostbox/spec/performance/#the-regression-gate). On the `fake` runtime a create makes 15 transactions, 7 of which write, an exec 3, whose writes are exec records, and a delete 9, 4 of which write. A commit syncs nothing unless it restarts the WAL, and a request's commits run on the store's writer thread ([domain](/hostbox/spec/domain/#records)). A create's answer waits for one sync of the WAL, on a thread of its own, and a delete waits for one more before it removes the disk. Waits that overlap share a sync, so a slow disk costs each answer that wrote about one sync, and costs a request that wrote nothing none: `/healthz` and a read answer while a sync is held.
Measured in a Linux virtual machine on its ext4 disk, on the `fake` runtime with no state folder: four clients each create a machine, wait for it, run `true` in it, delete it, and wait, for 30 seconds, while a fifth times `GET /healthz` every 20 ms. On the busy disk four `dd oflag=dsync` loops and a 512 MiB `dd conv=fdatasync` loop write to the same folder. Three runs a side, busy runs in ABBA order, each figure the median of the three with the range after it, against the same code with every commit made on the event loop:

| | busy, writer thread | busy, event loop | quiet, writer thread | quiet, event loop |
|---|---|---|---|---|
| create p95 (ms) | 442 (290–1055) | 608 (472–609) | 8.9 (7.7–32.7) | 10.7 (10.3–23.3) |
| `/healthz` p50 (ms) | 1.28 | 1.36 | 1.68 | 3.26 |
| `/healthz` p95 (ms) | 3.7 | 5.9 | 3.1 | 5.9 |
| `/healthz` max (ms) | 32 (25–310) | 1294 (1144–1599) | 27 | 43 |
| cycles in 30 s | 417 (392–557) | 388 (367–404) | 2865 (2708–3290) | 4565 (3511–4745) |

Create p95 on the busy disk is the wait for the sync, see below, and varies from run to run more than between the two; a longer series of 17 runs a side put its medians at 1.35 s and 1.10 s. The cost is throughput on a quiet disk: about a third fewer cycles on `fake`. A cycle makes 13 commits that write, and each now waits its turn on the writer thread and wakes the loop when it lands, about 0.7 ms of queue and 0.6 ms of commit, where on the loop it ran inline. On `fake` a runtime step costs nothing, so a cycle is little else; on a runtime whose launch takes hundreds of milliseconds it is a few percent. No answer pays it: quiet create p95 is lower.

**What a cycle writes.** On `fake` with its state folder, as `make load-churn` drives it, in that Linux virtual machine on its quiet ext4 disk, a cycle of create, exec, and delete makes 13 commits that write, 2 of them exec records, and the database keeps about 3.9 KiB of it. `hostboxd` writes about 420 KiB a cycle and the disk takes about 740 KiB, the difference being ext4's journal. By file, counted with `strace`: the WAL 345 KiB, 95%; checkpoints copying pages into the database 14 KiB, 4%; the fake's state file 3 KiB, with 3.3 syncs of the file and 3.4 of its folder a cycle; the log the rest. SQLite appends every page a commit dirtied to the WAL, whole, so a commit costs a 4 KiB page for each table and index it touches, about 6 a commit, and that is the multiple. [The trail](/hostbox/spec/api/#audit) of an agent token's requests makes no commit in a cycle, so `tests/perf/test_cost_counts.py` counts the same commits and frames for a cycle by an agent token with it as without. Its cost comes at the reaper's tick, every 15 seconds, or at each 1,000 entries: one commit on the exec records' connection, which no answer waits on, of 49 to 57 frames for 1,000 exec entries with short commands, about 0.05 an entry, and 1,147 for 1,000 with whole 4096-byte commands, since each such row takes a page of its own. A tick with nothing held makes a commit that writes nothing. An operation on a machine an agent token made writes one page more, its entry in `operations_of_maker`; one on a machine the owner made writes none. Two rules keep it there: an update sets only the columns whose values change, because SQLite rewrites the index entries of every column an `UPDATE` names, value changed or not; and the fake writes no state a call left as it was, as no real runtime writes a record for an exec. The Firecracker runtime writes an instance's record twice a launch and a disk's file and folder once each, and the Docker runtime writes no file of its own. Three runs a side, interleaved, medians, against the same code without the two rules:

| | quiet, both rules | quiet, without | four `dd oflag=dsync` loops, both rules | the loops, without |
|---|---|---|---|---|
| KiB `hostboxd` wrote a cycle | 420 | 512 | 420 | 511 |
| KiB the disk took a cycle | 740 | 906 | | |
| WAL frames a cycle | 86 | 108 | | |
| create p50 / p95 (ms) | 27.1 / 33.6 | 29.6 / 36.1 | 31.1 / 39.3 | 33.8 / 41.5 |
| cycles in 60 s | 5131 | 4777 | 3867 | 3823 |

The p95 is of the first 30 seconds. The loops' own writes fill the disk's count, so it is left out there. With the fake's state file off as well, the disk took 422 KiB a cycle: its syncs are most of the journal.

**The page size.** The store keeps SQLite's 4 KiB page. Scratch copies of the store at smaller pages, in that machine, three churn runs a size, interleaved, medians; the WAL from 40 cycles in one process:

| | 4096 | 2048 | 1024 |
|---|---|---|---|
| KiB of WAL a cycle (frames) | 344 (85.5) | 180 (88.9) | 101 (98.5) |
| KiB `hostboxd` wrote a cycle | 419 | 248 | 165 |
| KiB the disk took a cycle | 754 | 582 | 502 |
| create p50 / p95 (ms) | 25.9 / 31.6 | 25.8 / 31.3 | 25.7 / 31.8 |
| a checkpoint after 256 commits that each make a machine and its operation, 50,000 machines of history (ms) | 22.8 | 10.9 | 5.0 |
| the database at 50,000 tombstones (MiB) | 59.0 | 60.5 | 60.7 |

A cycle makes 13 commits at each size. The reads of `tests/store/test_store_history.py`, and the read behind the pool and `/metrics`, run the same SQLite instructions at each size and take the same time within a few microseconds, at 2,000 and at 50,000 machines of history, from SQLite's cache and from a new connection. With the four `dd` loops, a run's p95 followed its place in the order, about 40 ms first and about 220 ms third, at every size. A database takes a new page size only when it is rewritten: out of WAL mode, `PRAGMA page_size`, `VACUUM`, back into WAL mode. That took 0.1 to 0.16 s for 50,000 operations and 1.2 to 1.7 s for 500,000, a 300 MiB file, and needed free disk of about twice the database while it ran, for the copy and the rollback journal. Killed during the `VACUUM`, the database opens again whole, at its old page size, the journal rolled back. The WAL's limit of 16384 frames is 16 MiB at 1 KiB pages, and about as many commits as at 4 KiB.

**What a cycle writes on the real runtimes.** Measured on installs of one release on arm64, in a virtual machine under Apple's hypervisor with nested KVM, Ubuntu 24.04 with kernel 6.8, 6 vCPUs, ext4 on a virtio disk, the pool an xfs file on a loop device, nothing else running, Firecracker v1.17.0 and Docker Engine 29.1: serial cycles through the API of create, exec of `true`, and delete, on `base`, 20 on Firecracker and 40 on Docker. Writes and syncs by file come from `strace -f` on `hostboxd`, and on Docker on `dockerd` and `containerd` too, which slows a cycle; the disk's share from each cgroup's `io.stat` and the device's count, through 40 seconds after the last cycle for writeback, less a quiet 30 seconds' rate, on Docker in a run without `strace`. The store made 13 commits a cycle on each, and the database kept about 3.6 KiB a cycle. These are measurements, not targets.

| Firecracker | KiB written a cycle | syncs a cycle | KiB the disk took a cycle |
|---|---|---|---|
| `hostboxd`: the WAL | 340 | 3.1 | 408, with the four rows below |
| `hostboxd`: checkpoints | 9 | 0.05 | |
| `hostboxd`: the instance's record, twice a launch | 1.6 | 2, and 2 of its folder | |
| `hostboxd`: the disk, a reflinked copy of a blank one | 0 | 1, and 1 of its folder | |
| `hostboxd`: the jail's `vm.json` | 0.8 | 0 | |
| the jailer: its copy of the `firecracker` binary into the jail, written where the jails' filesystem has no reflinks | 3,299 | 0 | 0, removed before writeback |
| `firecracker`: the guest's writes to its disk | 72 | 3.0 | 68 |
| the system journal | | | 38 |
| the rest, by difference: mostly ext4's journal | | | about 460 |
| in all | 3,722 | 12.3 | 974 |

Where the jailer writes its copy, a machine that lives past the kernel's 30 seconds of writeback puts it on the disk. On the pool the copy is a reflink of hostbox's own, as [the Firecracker runtime](/hostbox/spec/runtime/#the-firecracker-runtime) says, and writes no data. One create, exec of `true`, and delete, with the machine kept about 66 seconds, on the same virtual machine with a 20 GiB pool, three times for each, the first just after the install:

| A machine kept 66 seconds | the pool's device, KiB | `hostboxd`'s cgroup on the pool, KiB | the `jailer` step |
|---|---|---|---|
| the jailer writes its copy | 6,845, 4,212, 4,138 | 6,440, 3,747, 3,744 | 20 to 25 ms |
| the jailer's copy is a reflink | 3,595, 907, 928 | 3,139, 449, 445 | 20 to 21 ms, and 82 under `strace` |

A first launch after an install also writes about 2.7 MiB more, either way. With five machines up, `Shmem` stayed within 20 KiB of where it was, and each microVM's cgroup held 2,555,904 bytes of the binary's clean pages.

| Docker | KiB written a cycle | syncs a cycle | KiB the disk took a cycle |
|---|---|---|---|
| `hostboxd`: the WAL | 344 | 3.1 | 380, with checkpoints |
| `hostboxd`: checkpoints | 9 | 0.03 | |
| `containerd`: its metadata store | 371 | 26.3 | 564, with the snapshotter's |
| `containerd`: the overlay snapshotter's store | 188 | 12.0 | |
| `dockerd`: its network store | 140 | 14.0 | 240, with the two rows below |
| `dockerd`: each container's config files | 35 | 15.0 | |
| `dockerd`: its volume store | 24 | 5.2 | |
| `containerd`, runc, and the shim: state on `/run`, a tmpfs | 90 | 5.3 | 0 |
| the system journal, with a line for every request: 16 lines a cycle, 5.8 of them `hostboxd`'s request lines | | | 606 |
| charged to the login session that drove the cycles, not identified | | | 565 |
| the rest, by difference: mostly ext4's journal | | | about 1,530 |
| in all | 1,201 | 81 | 3,882 |

At the default level a request that succeeds writes no line ([ops](/hostbox/spec/ops/#logs)). Measured so, 40 cycles a run, two runs a side in that virtual machine, the journal took 11.1 and 11.4 lines and 489 and 521 KiB a cycle, `hostboxd` none of the lines, against 17.4 lines and 640 and 692 KiB with a line for every request.

On Docker hostbox writes no file of its own; the engine writes a container, a volume, and a network endpoint for each machine into its stores, each with its own syncs, and the journal commits ext4 makes for those syncs are most of the rest.

**What the store's writer waits for.** No commit is made on the event loop, so these stall only the writes queued behind them and the answers that await those, each measured on that busy disk:

- The header sync of a WAL restart. It comes at most once per checkpoint, and `tests/store/test_loop_never_syncs.py` holds the writer thread's syncs to the restarts it made, and the loop's to none. A quiet run made 5 to 9 restarts in about 25 checkpoints, and a busy run 0 to 3 in 3 to 6. A restarting commit took up to 4.5 ms on the quiet disk and 1.25 s on the busy one.
- The checkpoint under the store's lock, once 16384 frames have gone into the WAL since it last restarted, about 3,000 commits that wrote on the `fake` runtime. Under steady writes the WAL restarts mostly this way: at full load on a Mac, 5 of 70 checkpoints took it. It held the lock 2.4 ms at most on the quiet disk, and 505 ms and 1.1 s at most in two busy runs that took it 11 times between them. Without it, a commit landing during each checkpoint grows the WAL without end: 10 MB after 300 such checkpoints in `test_the_wal_is_reused_under_sustained_writes`.
- SQLite's own writes, of the WAL and its `-shm` index. On ext4 such a write waits while the journal commits a block it needs, `do_get_write_access` or `__lock_buffer`. A busy run with no restart and no locked checkpoint had a commit of 671 ms, and another run one of 1.4 s.

On that busy disk the sync thread is busy 27 to 28 s of each 30 s run, and a create's slowest answers are almost all that wait: in the slowest 5%, the queue for the writer and the commit take at most 6 ms together, and the sync 0.5 to 2 s.

**A read on the event loop does not wait for the disk's journal.** On a `relatime` mount the first read of a file after each change notes its access time, and on ext4 that note needs room in the journal, which a busy disk holds: the loop thread's kernel stack showed `touch_atime` inside a `pread` of the database or its WAL, waiting in `__jbd2_log_wait_for_space` or `do_get_write_access`. So the store sets the no-atime inode flag, `FS_NOATIME_FL`, on the database and its WAL each time it opens them, through the descriptors SQLite holds, since closing a descriptor of its own would drop SQLite's locks on the file, and `hostbox/durable.py` sets it on every file it writes, among them the Firecracker runtime's records, which the loop reads. A file's owner may set it, so `hostboxd` needs no capability for it. ext4 honors it, as xfs and btrfs do; where a filesystem refuses it, a read notes its time as the mount says, and nothing else changes. `tests/store/test_reads_touch_no_atime.py` reads each such file after a change and checks that its access time stayed.

On the busy disk above, with a 256 MiB `dd conv=fdatasync` loop in place of the 512 MiB one, 12 runs a side in ABBA order:

| | without the flag | with it |
|---|---|---|
| `/healthz` max (ms), median | 41 (15–1409) | 16 (12–34) |
| runs with a `/healthz` over 250 ms | 5 | 0 |
| loop stalls over 200 ms, all runs | 9, each `touch_atime` in `pread` | 0 |
| create p95 (ms), median | 700 (283–1288) | 618 (288–1213) |
| cycles in 30 s, median | 351 | 371 |

The stalls are counted by a watchdog that reads the loop thread's kernel stack when its 20 ms heartbeat is 200 ms late. Create p95 and cycles moved less than they vary from run to run.

**Nor do a runtime's state files.** The Firecracker runtime writes an instance's record, and `fake` its state file, on a thread, awaited, during a launch, a resume, and a suspend ([runtime](/hostbox/spec/runtime/#the-rules-every-runtime-keeps)). `tests/store/test_loop_never_syncs.py` serves on `fake` with a state folder and holds the loop to no `fsync`, `fdatasync`, or `sync_file_range` at all, and `tests/api/test_slow_disk.py` holds the state file's write and checks that the create still answers and `/healthz` and a read answer while the machine waits.

A request that only reads waits for nothing the writer thread waits for: `tests/api/test_slow_disk.py` holds a create's commit and checks that `/healthz` and an agent's first read answer while the create and its retry wait, and that they still answer while another machine's converger commits behind it.

**Exec records do not wait for the disk.** An exec writes one row before the command and updates it after, through a second connection. No answer waits for those commits, so a power loss can lose the last few exec records.

**Where a Docker create's time goes.** Measured on installs of one release on arm64, in a virtual machine under Apple's hypervisor, Ubuntu 24.04 with kernel 6.8, 4 vCPUs and 7.7 GiB, ext4 on a virtio disk, the pool an xfs file on a loop device, nothing else running, Docker Engine 29.1 with the containerd image store holding 138 image records, 104 of them with the label `hostbox.template` from earlier builds, and 141 once an install loaded its `base`: one warm-up, then 40 serial creates of `base` through the API for each `egress` mode, each waited for, then an exec of `true`, then a delete. The `allowlist` machines name one host. "Every image" is code whose create listed every template image, untagged ones too, checked the proxy image twice, and loaded the proxy to hand over a policy; "tagged" listed the tagged ones and did the rest as described below; "now" reads the one template image a create names, as described below. The raw floor is the same Engine API calls, with the bodies hostbox sends, made by a script on the socket. The split by call comes from a build that timed each Engine API call into the operation's `steps`; its totals were within 1.5% of the plain build's. p50 / p95, in ms:

| | `none` every image | `none` tagged | `none` now | `allowlist` every image | `allowlist` tagged | `allowlist` now | raw floor, `none` / `allowlist` |
|---|---|---|---|---|---|---|---|
| Create to first exec | 614 / 789 | 258 / 298 | 116 / 133 | 841 / 983 | 445 / 472 | 295 / 317 | 87 / 99, 233 / 277 |
| `POST /v1/machines` to its `202` | 506 / 685 | 154 / 177 | 12 / 14 | 523 / 592 | 159 / 173 | 13 / 20 | |
| `202` to the operation's `succeeded` | 81 / 93 | 82 / 94 | 81 / 89 | 296 / 325 | 263 / 278 | 260 / 279 | |
| The first exec | 23 / 29 | 22 / 28 | 22 / 30 | 23 / 28 | 23 / 29 | 23 / 28 | 20 / 27, 19 / 24 |
| Delete | 47 / 59 | 48 / 54 | 50 / 56 | 245 / 263 | 217 / 230 | 212 / 238 | |

Now, by step, p50 in ms:

| Step | `none` | `allowlist` | Whose |
|---|---|---|---|
| The template image a create's answer waits for, read by its tag | about 8 | about 8 | The engine's: one inspect, or two at once for `<id>@<version>`. A listing would cost 151 here, since its label filter reads every image record the engine holds, 60 ms with no row returned, and each image it returns about 4 ms more |
| The rest of the answer: the checks, the commit, its sync | about 3 | about 3 | hostbox's |
| The disk: the volume checks, `xfs_quota`, the volume | 6 | 5 | The engine's 3, `xfs_quota` 1, hostbox's 1.5 |
| The machine network and the proxy joining it | | 22 | The engine's, 19 raw |
| Container create | 19 | 22 | The engine's, 17 and 22 raw |
| `/data`'s tree, start, inspect | 51 | 69 | The engine's, 48 and 66 raw |
| The resolver helper: create, start, wait, remove | | 87 | The engine's, 86 raw |
| The proxy image's check | | 6 | The engine's |
| The policy handed to the proxy | | 33 | The engine's exec, 18 raw, and the proxy's Python starting, about 15. A line on the running proxy's stdin through the engine's attach takes 2 in its place, measured on another host ([the split](/hostbox/perf/lima-ubuntu-24.04-nested/docker-create-split/)) |
| Between the steps: 5 observations, 5 commits, the waits | 8 | 9 | hostbox's |
| The first exec | 22 | 22 | The engine's, 20 and 19 raw |

Four things were hostbox's and avoidable. Each create listed the template images, though it names one template and version, where it now reads that one image by its tag and lists only when the listing `hostboxd` holds disagrees with the engine about it ([runtime](/hostbox/spec/runtime/#the-docker-runtime)). The template listing asked the engine for untagged images too, 104 rows and about 500 ms here, though no untagged image is a template ([runtime](/hostbox/spec/runtime/#the-docker-runtime)). An `allowlist` launch checked the proxy image twice, once before the start and again for the resolver helper, about 6 ms. And each policy handover, on every `allowlist` create and delete, loaded the proxy, its authority, and asyncio to write to a socket, 58 ms where an exec that loads only the control file took 33; it is now a line on the running proxy's stdin, with no process started, 2 ms where that exec took 35 ([the split](/hostbox/perf/lima-ubuntu-24.04-nested/docker-create-split/)). The order of a launch did not change: the uid, the capabilities, and the limits are in the create body, the resolver is taken before the proxy joins the network and the guest is ready, and a failed helper removes the guest.

So on this host `none` meets the 300 ms bar, at p50 116 and p95 133. `allowlist` meets it at p50, 295, and misses it at p95, 317: its raw floor alone is 233, and two container starts make most of it, the guest's and the resolver helper's, a container of its own on every create. Running the helper beside the proxy's join and policy is not made. On this host, on the "tagged" code, 40 creates each, `allowlist` create to first exec took 445 / 498 with the two in series, 420 / 452 with them run at once, and 430 / 459 with only the policy sent beside the helper: the helper and the join wait on one engine, so running them at once saves 25 ms. And run at once, a process the template starts with process 1 read the proxy's name from the engine's resolver in each of 20 launches ([runtime](/hostbox/spec/runtime/#the-docker-runtime)), where in series it did in 1 of 20, in which another call had joined the proxy first, and with only the policy beside the helper in none of 20. A create's cost no longer grows with the image records on the engine; `template ls`, the listing `hostboxd` holds, made every 15 seconds, and the first create after a build, a retag, or a removal of its template still pay a listing. What would move the rest is a warm path, below, which skips the container's create and start.

**Who joins the proxy, and what it costs.** The proxy joins a machine network only once that guest's resolver helper has run ([runtime](/hostbox/spec/runtime/#the-docker-runtime)). Measured on installs on the same virtual machine, the engine holding 1 image besides the installs' own, with a template whose image starts a probe with process 1 that asks the engine's resolver for an outside name and for the proxy's address backwards, connects out, and tries the proxy, each every 10 ms on its own ticks: where any call that mends the egress joined the proxy to every machine network, the probe read the proxy's name in 2 of 20 launches one at a time and none of 20 two at a time, and with the join kept for a guest whose helper ran, in none of 40, each kind's median interval 10.0 ms in every launch. `allowlist` create to first exec through the API, 20 creates a round, eight rounds of each in turn on one install: the median of the rounds' p50 387 with every network joined and 372 with the join kept, and the p95, 370 to 1701 and 410 to 1699, moved with other load on the host. A restart of `hostboxd` under 8 running `allowlist` machines, each asking the proxy for an allowed and a refused host every 0.5 seconds, missed no answer, since the proxy and its joins stay. An upgrade that replaces the proxy, under 8 machines made before it, left the allowed host unanswered for 2.3 to 2.8 seconds per machine, each answered again 0.3 to 0.8 seconds after the new proxy started, and the rollback for 1.0 to 1.5 seconds; the refused host was never answered, and a change of hosts after each reached the proxy. Since the new image is built, and each guest's helper run, before the old proxy goes, an upgrade under 4 machines, each asking for an allowed and a refused host every 0.2 seconds from its network namespace, left the allowed host unanswered for about 2.5 seconds per machine both when it built the image and when the image was there: the engine took 1.0 to 1.2 seconds to remove the old proxy and 0.6 to 0.9 to make and start the new one, which then joined the four networks and took the policy in one send, 0.7 to 1.1 seconds after its start. The build itself, 9 seconds, and the four helpers, 1.6, passed while the old proxy served. The refused host was never answered.

**A warm pool on Docker, proposed and not built.** A warm instance is a machine shell that exists before anyone asks: a disk and a started instance under a reserved machine id, made with the default spec. A create that matches the shell exactly takes it over in its own transaction: the same template digest, size, and disk size, `egress` `none`, no `env`, no snapshot, and no secrets. Any other create takes the cold path, because a container's environment and mounts are fixed when it is made. The runtime sees only ordinary calls, so the interface does not change.

The rules it would keep. `[pool] warm` is the number of shells for each template's newest version at the default size, and defaults to 0, so nothing changes unless the owner sets it. A shell holds a slot and its memory from the pool, as a running machine does. A shell is used once, by an exact match, and an instance that ran one machine's commands is never given to another; a takeover starts the next shell in the background. A shell is removed when a build makes its template version no longer the newest, at each start of `hostboxd`, so none outlives a restart or an upgrade, and first of all when a create would otherwise wait for a slot or for memory. Warm paths are built only if cold create to first exec measures above 150 ms on a Linux host, and they are done only when the same benchmark shows the warm bar met.

What the numbers say, from [the split on a 4-CPU Ubuntu 24.04 VM](/hostbox/perf/lima-ubuntu-24.04-nested/docker-create-split/), 30 creates a mode a round through the API, with the Mac under that virtual machine at a load average of 7.5 to 14. `none` took 159 to 205 ms at p50: the engine's container create, `/data`'s tree, and start are 57% of it, and with the disk and the operation's bookkeeping, which a takeover also skips, 109 of 159 ms. A takeover would leave the `202`, 17 ms, and the first exec, 29 ms: about 50 ms, under the warm bar, against 159. hostbox's own work is about a fifth of a cold create, 32 ms: trimming it could bring `none` under 150 on this loaded host, but not near the warm bar, and it does nothing for `allowlist`. The pool is not built: on the same virtual machine with nothing else running `none` took 116 ms, under the line, so it crosses 150 only when the host's CPUs are shared, and a shell needs a record the store counts against slots and memory without being a machine, its removal at a build, a start, and the pool's pressure, and a takeover in the create's transaction, which is more than one pull request. `allowlist` is above the line on any load, 295 ms quiet and 386 to 515 here, and a `none` shell does not serve it. Its largest step is the resolver helper, 109 ms and 28%, a container of its own on every create, then the guest's start, 82 ms, and the policy handed to the proxy, 43 ms, an exec that starts the proxy's Python. A shell for `allowlist` with no secrets, made with its network, its helper run, and the proxy joined, would leave the policy, the `202`, and the exec, about 90 ms against 386; a handover of the policy that starts no process would take most of its 43 ms on every create and delete.

**A template snapshot on Firecracker.** Boot each template once, wait until the guest agent answers, and take a Firecracker snapshot. A create then restores that snapshot and skips the boot. Firecracker's documentation says a restore maps the memory file privately and loads pages on demand, and that several microVMs can share one memory file. A restored guest needs three repairs that the same documentation names: its clock continues from the snapshot, its random number generator holds state that every clone shares, and its vsock connections are reset. After each restore `hostboxd` has the guest agent set the clock and reseed the kernel's generator before the guest is ready, as [runtime](/hostbox/spec/runtime/) says, and a template snapshot refuses a guest whose agent cannot reseed. Whether a different disk can be attached to each restored guest is an open question. If the answer is no, this lever is gone and the cold bar is the only Firecracker bar.

**A disk is copied, not formatted.** Making an ext4 filesystem on a new disk file for every create is avoidable work. The Firecracker runtime keeps one formatted, empty disk file per size and makes a sparse copy, or a reflink copy where the host filesystem has them.

Not planned: memory overcommit, a balloon that inflates to take back memory a guest holds, and page sharing between unrelated guests. Each trades the isolation bar for density. A microVM's balloon only reports the memory its guest frees, as [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) says, and the pool still counts each machine's whole `mem_mib`.

## How `hostbox bench` runs

`hostbox bench <scenario>` is the one tool. It drives a running `hostboxd` through `hostbox/client`, the same way an agent does.

| Scenario | What it does | Reports |
|---|---|---|
| `create-exec` | Create, run `echo <nonce>`, delete. One at a time | Create to first exec, and each phase |
| `start-exec` | Start a stopped machine, exec, stop | Start to first exec, and stop |
| `exec` | `true` in a running machine | Exec round trip |
| `raw` | The same runtime calls with no hostbox: the Engine API, or the Firecracker API and the guest agent | The floor, in the same run |
| `fake` | `create-exec` against the `fake` runtime | hostbox's own cost |
| `burst` | N creates at once, for N in 1, 2, 4, 8, 16, 32, on hostbox and then on the raw runtime. Each is created, used, and deleted. One burst is N samples a side | Creates per second and latency against N, beside the raw rate at the same N |
| `density` | Fill the pool with machines of a given size, then `exec` in each | Machines running, host memory per machine, exec p95 against the one-machine baseline |
| `resume` | Suspend a running machine, resume it, exec, and exec again. One machine for a run. Refused on a runtime without the `suspend` capability | Resume to first exec, the suspend, the memory image's size, and the second exec beside the first |

Each sample has a client-side total and phases. An operation keeps only its current phase and no timestamps for the ones before it, so `bench` times what the client sees: `accept` and `converge` for the operation, then `exec`, `stop`, and `delete`. A `resume` sample's total runs from the resume call to the first exec's answer. Its `suspend`, the whole suspend operation as the client waits for it, comes before that total and its `second_exec` after it, each a phase outside the total, so the first exec, which pays for the pages the guest touches again, can be read against the second. A resume that comes back with `processesPreserved` false started fresh, and is an error. The `raw` side times `disk`, `launch`, and `exec`. Inside a converge, `bench` reads the `steps` of the sample's own operation from the answer that ends its wait, so no other client's work and no extra call enters it, and `burst` has them too. The sum by `step` over every attempt is the sample's `steps`, with `rest`, the accept and the converge less those steps, for the API's answer and wait, the store, and the converger around the runtime's calls. Both phases count, because the converger can begin the operation's first step as soon as the create commits, before its answer reaches the client, and on a busy host often does. A sample whose `rest` comes out below zero, whose steps cannot be read, or whose operation left some out, has `steps` null, a split not to be trusted, and so does its run. A run's `steps` is each step's median and its share of the total. `scripts/bench-engine-trace.py` attributes the rest, and its timings are not reported. API overhead is the hostbox total minus the `raw` total, measured in alternating rounds of one run.

Each run writes one JSON line: the host's CPU model, CPU count, memory, kernel, whether it is a virtual machine, the runtime and its version, the hostbox commit, the template digest, what a 3-row `FULL` commit costs on that disk, the load average before and after, the scenario's settings with the samples a side, the sample count, for `resume` each sample's `image_bytes`, the memory image's size as the runtime lists it after the suspend, and the run's median of it, the error count, the work check, the percentiles, and every raw sample. Runs that set or check a bar are committed under `docs/perf/<host>/`. `docs/perf/README.md` holds a table generated from those files, and a gate test fails if the table and the files differ.

`hostbox bench` measures one operation at a time or a short burst, and it can compare two builds. The load tests in [ops](/hostbox/spec/ops/#load-tests) run for minutes to hours and check that nothing leaks or breaks. Both are needed. Only `bench` numbers appear on this page.

## Keeping it honest

Every reported number answers seven questions. `hostbox bench` is built so that most answers are in its output.

| Question | How `bench` answers it |
|---|---|
| 1. Why not double? Name the limiter | The phase breakdown says where the time went. A separate run with `py-spy` on `hostboxd`, and `pidstat` on the engine or the Firecracker processes, names the limiter. That run's timings are thrown away, because a profiler slows the work. A report with no named limiter is marked inconclusive |
| 2. Was it tuned? | Both sides of a comparison run the release build, the production `synchronous` setting, a template that is already on the host, and the same pool settings. The output records each. A comparison in which one side ran with defaults is not reported |
| 3. Did it break limits? | The report does the arithmetic: creates per second times the engine time per create against the CPUs, and commits per second against the disk's measured `fsync` rate. A create to first exec under the `raw` floor of the same run is a bug in the benchmark, and the run fails |
| 4. Did it error? | Every scenario counts failed requests, failed operations, non-zero exits, and wrong output. A run with one error reports the error, no percentile, and no rate. The warmup counts: its timing is left out, and a failed warmup puts its error in every run after it, and makes a comparison inconclusive |
| 5. Does it reproduce? | At least 5 runs, with the sides of a comparison alternating. The report gives the median and the range. A gap inside the range is "no measurable difference" |
| 6. Does it matter? | Create to first exec is the headline. A phase or a micro-measurement is reported as a share of it |
| 7. Did it even happen? | The exec returns a nonce that the client made, so a cached or skipped command cannot pass. Each removal is followed by a count of the runtime's own list, so a machine that was never made or never removed is caught. `create-exec` removes one machine a sample. `exec` and `start-exec` keep one machine for a run, and a failed removal is one more sample with an error. A run with no samples has the status `no_samples` |

Before any run, `bench` records `uptime` and the CPU count. On a busy host it says so in the output, and the report carries the note.

## The regression gate

A latency gate on a shared CI runner fails for one of two reasons: the code got slower, or the runner had a bad minute. The gate has three layers, ordered from the one noise cannot touch to the one it can.

**1. Counts, in the gate.** `tests/perf/test_cost_counts.py::test_costs_are_pinned` runs create, exec, start, stop, and delete on the `fake` runtime and counts transactions, commits that write, the frames every commit appends to the WAL, syncs of the WAL, and runtime calls for each. Overlapping waits can share a sync, so the syncs are a ceiling. The expected counts are in `tests/perf/costs.toml`. A pull request that adds a transaction to the create path fails until it changes that file, and the change is then in front of the reviewer. This layer has no timing in it, so it runs in the gate and never flakes. It catches the common regression: an extra query, an extra commit, an extra runtime call.

**2. Ceilings, in the runtime jobs.** The `docker` and `kvm` CI jobs run `create-exec` and `exec` 30 times each and fail if create to first exec p95 is above 2 seconds, if exec p95 is above 500 ms, or if any sample errors. These are the bar's own "within seconds", about ten times the expected value. Noise does not reach them: the worst p95 measured was 617 ms. They catch a broken path, not a slow one.

**3. A comparison in one job.** The `bench` job builds the merge base and the head, starts each `hostboxd` from its own checkout on the same runner, and runs `create-exec` and `exec` in alternating rounds: base, head, base, head, 10 rounds a side (a guess), 20 samples a round. The statistic is each round's median. The job fails when both of these hold:

- The median of the head's rounds is more than 1.15 times the base's (a guess).
- A one-sided exact rank-sum test over the 20 round medians gives p below 0.01.

A failure runs once more with 20 rounds a side. The job is red only if the second run fails too.

This works on a noisy runner because both builds see the same machine within seconds of each other, so whatever slows one round slows its neighbour. The gate never compares against a number from another runner or another day. The ratio is the regression it claims to catch: 15 percent or more. A smaller one passes, and shows up in the trend of the committed runs instead.

The thresholds are guesses until they are calibrated. Calibration runs the job 20 times with the same commit on both sides. If more than one of the 20 fails, the ratio is widened until at most one does, and the new value and the 20 results are committed. Until that calibration is in the repo, the job reports and does not block.

The comparison function is pure and tested in the gate: `tests/perf/test_compare.py::test_planted_regression_fails`, `::test_same_distribution_passes`, and `::test_error_in_either_side_is_inconclusive`, over recorded samples. `::test_each_daemon_runs_its_own_checkout` plants a slowdown in a copy of the base and sees it through two real daemons.

## What a 2 GiB Docker Desktop pool cannot show

Docker Desktop on a Mac is a development setup. Its numbers do not stand in for a host.

- **Density.** The pool holds four 512 MiB machines against the seven of the scale rows, on CPUs the Docker VM shares with whatever else runs there, and `overhead_mib` cannot be measured with four samples.
- **Creates per second at scale.** The engine runs inside a virtual machine. The 7.0 per second measured there says nothing about an engine on a Linux host.
- **Anything about Firecracker.** Docker Desktop has no `/dev/kvm`: no boot time, no suspend, no resume, no template snapshot, no nesting cost.
- **amd64.** The Mac builds and runs arm64.
- **What a commit costs.** macOS `fsync` does not force data to the drive, and a container's disk on the Mac is a file inside a virtual machine.
- **Disk and I/O limits.** Docker Desktop gives hostbox no per-disk size limit and no block device to throttle, so two of the isolation limits cannot be shown to cost or to hold.
- **Noisy neighbours under real contention.** The VM has several times the CPUs of a pool of 4, so a guest that spins a CPU takes nothing from its neighbours. The `noisy` test passes for the wrong reason.
- **The install.** There is no Linux host to install on.

A scale run takes `burst`, `density`, and `resume` on the 8 vCPU, 16 GiB host that the scale rows name, on both runtimes, and commits the runs. Until then every scale number on this page is arithmetic or a guess.
