# 7. Memory, sleep, and waking up

A program inside a microVM frees 500 MB. The guest reports more free memory, but the host sees no change. Which number matters if you want to start another machine?

You'll compare the two kernels' memory counters as a program allocates and releases pages. Then you'll suspend a running machine and check what happens to its clock and processes when it resumes.

**Allow about 12 minutes.** You'll need [chapter 4](/hostbox/guide/04-what-a-microvm-is/), [chapter 6](/hostbox/guide/06-disks-that-share/), and the same Firecracker lab. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Why the guest and host report different memory use

Memory is what limits how many machines fit on a host. When a container's process gives memory back, it goes to the host's kernel, because there is only one. In a microVM there are two, and they don't talk:

| | The guest's kernel | The host's kernel |
|---|---|---|
| A guest program frees 500 MB | Marks the pages free | Sees nothing. They were written once, so they stay |
| A guest program wants 500 MB | Hands out free pages | Sees page faults, one by one |

## Page faults, huge pages and memory balloons

**A page fault.** Memory you ask for isn't there yet. The kernel only notes that you may have it. The first touch of each page stops the program. The kernel finds a free page, clears it, puts it in the table, and lets the program go on. That stop is a [page fault](https://docs.kernel.org/admin-guide/mm/concepts.html).

A guest can do this twice: once in its own table, and once in the second one from chapter 4. The second one is an exit.

**Huge pages: fewer, bigger faults.** A page is 4 KiB. For 1 GiB that is 262,144 faults. The CPU can also map [2 MiB in one step](https://docs.kernel.org/admin-guide/mm/transhuge.html): 512 faults for the same memory, and a shorter walk through the tables. The host needs 2 MiB free **in one piece** for each.

**A balloon: a guest that says what it doesn't need.** A [balloon](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/docs/ballooning.md) is a driver inside the guest that talks to the host about memory. hostbox uses its gentle half, **free page reporting**: the guest keeps telling the host which pages it is not using, and the host takes those back. The next touch is a normal fault again.

These three are all you need for the first exercise. Sleep comes after it.

## Try it: watch memory go and come back

In the lab, as root, with `demo` running, run `work=$(mktemp -d) && cd "$work"` and stop on failure. Save both files there, away from the installed data. This script asks both kernels the same question. Save it as `mem.sh`:

```sh
g=/sys/fs/cgroup$(cut -d: -f3 /proc/$(pgrep -nx firecracker)/cgroup)
echo "$1: the host holds $(($(cat $g/memory.current) / 1048576)) MiB," \
  "the guest uses $(hostbox-lab exec demo -- 'awk "/MemTotal/ {t=\$2} /MemAvailable/ {print int((t-\$2)/1024)}" /proc/meminfo') MiB"
```

And this as `eat.py`. It takes 300 MiB, touches every page of it, holds it for 5 seconds, and ends:

```python
import time
block = bytearray(300 << 20)
block[::4096] = bytes(len(block[::4096]))
time.sleep(5)
```

```console
# hostbox-lab push demo eat.py
# bash mem.sh "idle"
idle: the host holds 55 MiB, the guest uses 18 MiB
# hostbox-lab jobs start demo -- 'python3 eat.py'; sleep 3; bash mem.sh "holding 300 MiB"
job_80677b769c12 running
holding 300 MiB: the host holds 365 MiB, the guest uses 322 MiB
# sleep 3; bash mem.sh "just freed"
just freed: the host holds 365 MiB, the guest uses 20 MiB
# sleep 10; bash mem.sh "10 s later"
10 s later: the host holds 69 MiB, the guest uses 20 MiB
```

Read the four lines slowly:

1. This is a 512 MiB machine, and the host holds 55. Nobody pays for memory that was never touched.
2. The guest touched 300, and the host supplied it.
3. The program ended. **The guest is back at 20, and the host still holds 365.** That is the gap from the table above.
4. A few seconds later, the guest had told the host which pages were free.

Are they on huge pages? Nearly all:

```console
# grep -E "Rss|AnonHuge" /proc/$(pgrep -nx firecracker)/smaps_rollup
Rss:               70020 kB
AnonHugePages:     67584 kB
```

## Try it: put a machine to sleep

Start `demo` fresh (`hostbox-lab stop demo; hostbox-lab start demo`). Then start something that counts, one a second, and note three things: the count, how long the guest thinks it has been up, and the time.

```console
# hostbox-lab jobs start demo -- 'i=0; while :; do i=$((i+1)); echo $i > /tmp/count; sleep 1; done'
# look() { hostbox-lab exec demo -- 'cat /tmp/count; cut -d" " -f1 /proc/uptime; date +%T'; }
# look
6
5.81
08:28:02
# time hostbox-lab suspend demo
demo suspended
real	0m2.243s
# pgrep -xc firecracker
0
# ls -lsh /var/lib/hostbox/installs/*/images/*
 43M -rw------- 1 root root 512M Dec 23 16:28 mem
4.0K -rw------- 1 root root  136 Dec 23 16:28 meta
4.0K -rw------- 1 root root   32 Dec 23 16:28 run
8.0K -rw------- 1 root root 6.6K Dec 23 16:28 state
```

There is no process any more. (Suspending took ten times as long as waking will: everything had to be written, checked for zeros, and flushed to disk.) The machine is a folder. `mem` is its RAM: 512 MiB long, and 43 on disk, because the untouched and freed parts are **holes**, chapter 6's trick again. `state` is the CPU's registers and the devices, in under 7 KB.

Wait 20 seconds and wake it:

```console
# time hostbox-lab resume demo; look
demo running
real	0m0.196s
6
6.01
08:28:24
```

(The guest's clock is in UTC, and `ls` shows the lab's own time, 8 hours ahead.) The clock on the wall moved 22 seconds. The guest lived for 0.2 of them. The program is at 6 and carries on, and never knew. (hostbox sets the guest's clock after a resume. The uptime is left as it was.)

## How Firecracker suspends and resumes a guest

**A suspend** ([`suspend_instance`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/firecracker.py)) flushes the disk, pauses the CPUs, has Firecracker write both files, turns zeros into holes, and only then ends the process. The slot is free for somebody else.

**A resume** is the clever one. The simple way is to let the kernel read `mem` back page by page, as the guest touches it. That gives small pages and a slow machine, as the next section shows. So hostbox fills the memory itself, in big pieces: Firecracker loads with its memory empty, hostbox pours the file in, and only then does the guest run. It uses [`userfaultfd`](https://docs.kernel.org/admin-guide/mm/userfaultfd.html), which lets a program answer another program's page faults:

```mermaid
sequenceDiagram
    participant H as hostboxd
    participant F as a new Firecracker
    participant K as the host's kernel

    H->>F: load this state. For memory, ask me
    F->>K: (touches a few pages while loading)
    K->>H: somebody touched this empty page
    H->>K: here it is, from the file
    H->>K: freeze Firecracker, fill in all the rest on huge pages, thaw
    H->>F: run
```

Three details show what waking somebody up really involves:

| Detail | Why |
|---|---|
| The network cable is unplugged until the memory is in place | A packet that arrives early would be written to memory, and then overwritten by the image |
| Fresh random bytes go into the guest's kernel | Its random numbers came from a file. Nobody should be able to replay them |
| The image is deleted just before the guest runs | One sleeper, one waker. Two copies of a machine would both think they own its disk, its keys, and its identity |

<details>
<summary>More detail: how big pages stay available, and what happens on an older kernel</summary>

- **Before a boot,** if the host has no free 2 MiB blocks, [`make_room`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/huge_pages.py) has the kernel drop some of its file cache. It does this at most twice for each boot, and within a budget, so that starting machines can't keep emptying the host's cache.
- **While a guest runs,** it reports free memory in blocks of 2 MiB, so scattered free pages can't be reported. Process 1 tells the guest's kernel to keep tidying its free memory into whole blocks ([`compactFreely`](https://github.com/hwennnn/hostbox/blob/main/agent/main.go)). The balloon itself has a size of 0 and never inflates.
- **A resume** needs `/dev/userfaultfd`, on Linux 6.1 or newer. Without it, hostbox maps the file and copies every page over itself. That works, and is slower.

</details>

## Slow builds and memory that stayed allocated

**Small pages, twice.** A small Go build took 13 s in a container, and between 135 and 485 s in a microVM on the same host. The CPU was fine. The disk was fine. But a build touches a lot of new memory, and the first touch of each 4 KiB page cost 150 to 320 µs. This host is itself a virtual machine, so each fault went down two floors and back.

Later the same thing came back in disguise. A resume took a third of a second, and then the first look at a web page took so long that hostbox gave up on it. The memory came from a file, in 4 KiB pages.

**The desktop that would not let go.** A machine closed its browser and still held 698 MiB on the host, where a container held 1. Nobody had told the host that the pages were free.

| | Before | Now |
|---|---|---|
| A cold Go build, nested | 135 to 485 s | 15.6 s |
| First look at a page after a resume | 22 to 28 s, and then refused | 1.4 to 1.6 s |
| Given back by a closed desktop, of about 1,600 MiB | Nothing | 864 to 956 MiB in about 10 s |

(Where these come from: [the build and the resume](/hostbox/spec/performance/#guest-memory-on-a-nested-host), [the desktop](/hostbox/perf/desktop-cost/#memory-a-microvm-gives-back).) All of them are from nested labs. On a host with its own `/dev/kvm`, small pages are expected to cost far less, and nobody has measured it.

## When to suspend, stop or keep a guest running

**Why not reserve huge pages for guests?** Linux can set 2 MiB pages aside at boot, and it was as fast. But that memory is then gone for everything else, used or not. Asking for them each time costs nothing when nobody is there.

**Why not inflate the balloon?** Somebody must then decide how much to take, from outside, without knowing what the guest is about to do. Take too much and the guest kills its own programs. Reporting has no such number.

**Why not just leave idle machines running?** They keep their memory, and a microVM's kernel wakes up on a timer, so it is never quite idle. A sleeping desktop uses no memory and no CPU, only 764 to 773 MiB of disk. An idle one costs [about 0.8 s of CPU a minute on nested Firecracker, and 0.2 s on Docker](/hostbox/perf/desktop-cost/).

**Then why not suspend them all, and never stop one?** A memory image fits only a Firecracker that reads its format, on the same kind of CPU. A disk can be booted by anything. So a stop is the safe rest: it loses every running program, and keeps the disk. A suspend keeps the programs, and is more fragile. The default is a stop.

**Why no suspend on Docker?** The processes are in the host's kernel, with their open files and sockets spread through it. There is no single block of memory to save. Tools such as [CRIU](https://github.com/checkpoint-restore/criu) collect the pieces, and it is hard work with many exceptions. A microVM's whole world is one block and a few registers, so saving it is the easy part.

## Check yourself

1. A guest has 2048 MiB, used 1,500 for a minute, and now uses 100. What would the host hold if there were no balloon, and why can't it just take the pages back?
2. Your suspended machine's `mem` file says 512M and takes 43M. Where are the other 469?
3. A machine is suspended on Monday and resumed on Friday. Name two things inside it that would be wrong if nobody fixed them.

<details>
<summary>Answers</summary>

1. About 1,500. To the host, those pages hold data. Only the guest's kernel knows that the data is garbage.
2. Nowhere. They were zero or free, so they became holes in the file.
3. Its clock, and its random numbers. A third is the network: every connection it had open is long dead, and its programs find that out for themselves.

</details>

**Next:** [8. One way out](/hostbox/guide/08-one-way-out/): how a machine reaches the internet, and how it doesn't.
