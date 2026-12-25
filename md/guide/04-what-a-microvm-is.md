# 4. What a microVM is

On the host, Firecracker looks like a single Linux process. Inside that process, another Linux kernel boots and starts its own processes. How does the guest kernel run on the host CPU without taking control of it?

You'll boot a microVM with four HTTP requests, then inspect a running hostbox microVM to see how Firecracker and Linux's KVM divide the work.

**Allow about 15 minutes.** You'll need [chapter 2](/hostbox/guide/02-what-a-container-is/) and [the lab with Firecracker](/hostbox/how-to/make-a-lab/#5-add-firecracker). Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Why give the guest its own kernel?

Chapter 2 ended on `uname -r`: the container and the host printed the same kernel. Every system call a container makes lands in the kernel that also guards your files. A filter makes that surface smaller. It does not make it someone else's.

So give the guest a kernel of its own. Then its system calls end inside the guest, and a bug they trigger breaks the guest's kernel, not yours.

A guest kernel still needs to set up memory, handle interrupts and shut down its CPUs. The hardware has to limit those operations to the guest while letting ordinary instructions run directly on the host CPU.

## Guest mode, VM exits and KVM

**Guest mode.** Your CPU has a mode for this (Intel calls the feature VMX, AMD SVM). In it, the guest's code runs at full speed, its kernel included. Adding two numbers, calling a function, making a system call to the guest's own kernel: none of it involves the host.

**Exits.** Some things the CPU will not do in guest mode: touch a device, or touch memory nobody has given it. Then it stops the guest and hands control to the host, with a note saying why. That is a **VM exit**. The host deals with it and lets the guest continue. Almost everything a guest makes your host do starts with an exit.

**KVM.** [KVM](https://docs.kernel.org/virt/kvm/api.html) is the part of Linux that drives this mode. A program opens `/dev/kvm`, asks for a VM, gives it memory and virtual CPUs, and calls `KVM_RUN` on each virtual CPU from a thread. That call returns only when there is an exit KVM can't finish alone. The program is then called a **VMM**, a virtual machine monitor, and its heart is a loop:

```text
loop:
    KVM_RUN                      # the guest runs, maybe for a long time
    why did it come back?
        it wrote to a device  -> do what that device would do
        it shut down          -> stop
```

**Two page tables.** The guest's kernel has page tables, as any kernel does, and it believes they lead to real memory. They lead to **guest physical addresses**, which are made up. The CPU then walks a second set of tables, which only KVM writes, to find the real page. So the guest may say "my page 5 is at physical address 0x3000". Then the CPU asks the second table where 0x3000 is, and it may be anywhere in the host's memory. A guest can put anything it likes in its own tables. There is no number it can write there that names a page of the host's, because the second table has no entry for one.

```mermaid
flowchart LR
    A["address in a<br/>guest program"] -->|"the guest's page tables:<br/>the guest writes these"| B["guest physical<br/>address"]
    B -->|"second-stage tables:<br/>only KVM writes these"| C["a page of the<br/>VMM's own memory"]
    B -.->|"no entry"| D["exit: KVM adds a page,<br/>or the VMM is asked"]
```

This is the wall. It is a lookup that the CPU does on every access, and not a list of things somebody remembered to forbid.

## What Firecracker adds, and what it leaves out

KVM gives you CPUs and memory. A computer also needs a disk, a network card, and a way to start. That part is the VMM's job, in normal user code, and it is where most of the code is. [QEMU](https://www.qemu.org/docs/master/system/introduction.html) can imitate decades of real hardware. [Firecracker](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/docs/design.md) imitates almost nothing:

| | Firecracker |
|---|---|
| Has | A block device, a network card, a vsock (chapter 5), a balloon (chapter 7), a serial port, and a few smaller parts such as a clock and a random source |
| Leaves out | BIOS, USB, sound, graphics, and everything old. hostbox also turns PCI off |
| Is told what to do by | A small HTTP API on a Unix socket |
| Runs | One microVM per process |

**Virtio: devices that admit they are fake.** Imitating a real disk controller takes a lot of exits, one for each register. [Virtio](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) skips the act. The guest and the VMM share a ring of requests in the guest's memory. The guest writes "read these 8 sectors into this page", and rings one doorbell. The VMM reads the ring, does the read on a normal file, and sends one interrupt back.

**Kernel plus root, and no bootloader.** A real computer finds a bootloader, which finds a kernel. Firecracker is handed the kernel as a file, copies it into the guest's memory, and points the first CPU at it. The root filesystem is another file, shown as the disk `/dev/vda`.

**The jailer: chapter 2, used on the VMM.** Say a guest finds a bug in Firecracker's virtio code and takes the process over. It is now a normal process on your host. So Firecracker is started by a small program, [the jailer](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/docs/jailer.md), which puts it in a cgroup, a chroot, and namespaces, and drops to an unprivileged user. Firecracker then adds [its own seccomp filter](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/docs/seccomp.md). A microVM is a virtual machine inside a container.

## Try it: boot one by hand

Open **two shells** in the [Firecracker lab](/hostbox/how-to/make-a-lab/#5-add-firecracker). In each fresh Mac Bash, [restore the Firecracker record and run `enter_lab`](/hostbox/how-to/make-a-lab/#return-to-this-lab). Stop on any mismatch. Only inside the verified guest run `sudo -i` in each shell. You need three files, and the lab already has them: Firecracker, a kernel, and a root filesystem.

Keep the managed `demo` running. In the **first Linux lab shell**, paste the entire block once. Stop on any error.

```bash
test "$(id -u)" = 0 && test -x /usr/local/bin/hostbox-lab &&
cd /root && mkdir -m 700 fc && cd fc &&
reply=$(timeout 10 hostbox-lab get --host . demo --json) &&
demo=$(printf "%s" "$reply" | jq -er 'select(.state=="running") | .id | select(startswith("m_"))') &&
printf '%s\n' "$demo" > demo.id &&
ln -s /opt/hostbox/*/bin/firecracker firecracker &&
test -x firecracker &&
cp /var/lib/hostbox/templates/vmlinux-* vmlinux &&
cp /var/lib/hostbox/templates/base-*.ext4 root.ext4 || exit 1
python3 -I -c '
import os, select, signal
from pathlib import Path

pid = os.getpid()
fd = os.pidfd_open(pid)
poll = select.poll()
poll.register(fd, select.POLLIN)
if poll.poll(0):
    raise SystemExit("Unexpected process state")
signal.pidfd_send_signal(fd, 0)
os.close(fd)
born = Path("/proc/self/stat").read_bytes().rsplit(b") ", 1)[1].split(b" ")[19]
if not born.isdigit() or int(born) <= 0:
    raise SystemExit("Missing process birth tick")
record = f"{pid} {int(born)}\n"
with open("manual.pid", "x") as out:
    if out.write(record) != len(record):
        raise SystemExit("Incomplete process record")
    out.flush()
    os.fsync(out.fileno())
os.execv("./firecracker", ["./firecracker", "--api-sock", "fc.sock"])
'
```

Wait for the API socket. In the **second Linux lab shell**, paste the next block. Keep this shell open through the stop step. Each request must return 204.

```bash
ready=no
configured=no
load_manual() {
  cd /root/fc && read -r pid born < manual.pid && read -r demo < demo.id
}
same_demo() {
  local reply now
  reply=$(timeout 10 hostbox-lab get --host . demo --json) &&
  now=$(printf "%s" "$reply" | jq -er 'select(.state=="running") | .id') &&
  test "$now" = "$demo" && test "$now" = "$(cat demo.id)"
}
manual() {
  timeout 10 python3 -I - "$pid" "$born" "$1" <<'PY'
import os, select, signal, sys
from pathlib import Path

pid, born, action = sys.argv[1:]
proc = Path("/proc") / pid
fd = os.pidfd_open(int(pid))
poll = select.poll()
poll.register(fd, select.POLLIN)
expected = [b"./firecracker", b"--api-sock", b"fc.sock", b""]
tick = (proc / "stat").read_bytes().rsplit(b") ", 1)[1].split(b" ")[19]
if (Path("manual.pid").read_text() != f"{pid} {born}\n"
        or not tick.isdigit() or int(tick) <= 0 or tick != born.encode()
        or not (proc / "cwd").samefile(".")
        or not (proc / "exe").samefile("firecracker")
        or (proc / "cmdline").read_bytes().split(b"\0") != expected
        or not Path("fc.sock").is_socket() or poll.poll(0)):
    sys.exit("Manual process changed")
sockets = {os.readlink(f) for f in (proc / "fd").iterdir()}
rows = [line.split() for line in Path("/proc/net/unix").read_text().splitlines()]
if not any(len(r) == 8 and r[7] in ("fc.sock", "/root/fc/fc.sock")
           and f"socket:[{r[6]}]" in sockets for r in rows):
    sys.exit("Missing manual socket")
if action == "stop":
    signal.pidfd_send_signal(fd, signal.SIGTERM)
    if not any(events & select.POLLIN for _, events in poll.poll(5000)):
        sys.exit("Manual process did not exit")
    print("Manual process exited")
PY
}
put() {
  local code
  manual check &&
  code=$(curl -q --noproxy '*' --max-time 5 -sS --unix-socket fc.sock -X PUT \
    "http://localhost/$1" -d "$2" -o /dev/null -w '%{http_code}') &&
  test "$code" = 204 && echo "$code"
}
if load_manual && same_demo && manual check; then
  ready=yes
  echo "Manual process verified"
else
  echo "Check failed. Stop here." >&2
fi
```

Continue only after “Manual process verified”. If initialization failed, check the two shells and retry initialization only. Never relaunch over an existing directory. Keep the second shell open. Paste the following configuration once. On any failure skip directly to **Stop only the manual machine** in this shell. That block needs only initialization, even if no request succeeded. If identity checks fail, inspect the lab without sending a signal.

```bash
configured=no
if test "$ready" = yes && same_demo &&
put machine-config '{"vcpu_count": 1, "mem_size_mib": 256}' &&
put boot-source '{"kernel_image_path": "vmlinux", "boot_args": "console=ttyS0 reboot=k panic=1 quiet init=/bin/bash"}' &&
put drives/root '{"drive_id": "root", "path_on_host": "root.ext4", "is_root_device": true, "is_read_only": true}' &&
ps -L -o tid,comm -p "$pid" && grep VmRSS "/proc/$pid/status"; then
  configured=yes
else
  echo "Setup failed. Skip to Stop only the manual machine." >&2
fi
```

Example output

```text
204
204
204
    TID COMMAND
  83741 firecracker
  83742 fc_api
VmRSS:	    1780 kB
```

A computer with one CPU, 256 MB, and one disk, and it has used under 2 MB so far. Only after all three 204s, press the power button once in the second shell. On failure skip to **Stop only the manual machine**.

```bash
if test "$configured" = yes && same_demo && put actions '{"action_type": "InstanceStart"}' &&
ps -L -o tid,comm -p "$pid" && grep VmRSS "/proc/$pid/status"; then
  echo "Boot requested"
else
  echo "Boot failed. Skip to Stop only the manual machine." >&2
fi
```

Example output

```text
204
    TID COMMAND
  83741 firecracker
  83742 fc_api
  83754 fc_vcpu 0
VmRSS:	   36256 kB
Boot requested
```

One new thread, `fc_vcpu 0`. **That thread is the CPU.** Look at the first shell, and press Enter there to get past Firecracker's log lines. The **first shell** now shows the Firecracker guest’s `root@(none):/#` prompt. The `init=/bin/bash` setting made Bash its process 1. Run the next commands only at that guest prompt, shown here as `#`. The second shell stays on the Linux lab host.

```console
# mount -t proc proc /proc; mount -t sysfs sys /sys
# uname -r
6.1.188+
# cat /proc/1/comm; ls -d /proc/[0-9]* | wc -l
bash
53
# grep MemTotal /proc/meminfo; nproc
MemTotal:         237728 kB
1
# ls /sys/block /sys/class/net
/sys/block:
vda

/sys/class/net:
lo
# grep -E "CapEff|Seccomp:" /proc/self/status
CapEff: 000001ffffffffff
Seccomp:        0
```

- `uname -r` is not the host's. Chapter 2 never got that.
- 53 processes, and you started one. The rest are threads of the guest's own kernel.
- `CapEff` is all ones, with no filter: the open door from chapter 2. Here it is the front door of somebody else's house. This shell is root over a kernel that owns one file and 256 MB.

**Watch the exits.** KVM counts them. Return to the **second shell on the Linux lab host**. Here `exits` is all of them, and `mmio_exit_user` is those that KVM passed on to Firecracker:

```console
# (cd /sys/kernel/debug/kvm/"${pid:?check the manual process first}"-* && grep . exits mmio_exit_user)
```

I read them before and after three things in the guest:

| In the guest | All exits | Of those, to Firecracker |
|---|---|---|
| Nothing, for 5 seconds | 42 | 0 |
| `i=0; while [ $i -lt 1000000 ]; do i=$((i+1)); done` | 2,103 | 237 |
| `printf "%01000d\n" 0`, which prints 1,000 zeros | 1,388 | 1,344 |

A million rounds of a loop needed almost nobody. (Most of the 237 is the console showing the line as it was typed.) A thousand characters on a serial port cost over a thousand exits, because this port takes one byte at a time. Work inside is close to free. Touching a device is not. That is why virtio batches, and why hostbox turns the serial port off.

> **Recorded crash in the first shell. Do not run this command.** It crashes the kernel of the machine that receives it.
>
> `root@(none):/# echo 1 > /proc/sys/kernel/sysrq; echo c > /proc/sysrq-trigger`
>
> The guest printed the panic and reboot messages.
>
> `[   22.957678] sysrq: Trigger a crash`\
> `[   22.961402] Kernel panic - not syncing: sysrq triggered crash`\
> `...`\
> `[   23.050669] Rebooting in 1 seconds..`
>
> Firecracker then logged its exit on the Linux lab host.
>
> `2026-12-23T16:26:25.879265334 [anonymous-instance:main] Vmm is stopping.`\
> `2026-12-23T16:26:25.881834660 [anonymous-instance:main] Firecracker exiting successfully. exit_code=0`

**Stop only the manual machine.** The crash above is a read-only record. Use this same stop block after a failed setup or boot request. In the **same second Linux lab shell**, paste the whole block below. It checks the saved process and running demo, sends TERM only to the manual process through its Linux process handle and waits up to five seconds. If either confirmation is missing, stop here and inspect the lab. Never guess a PID.

```bash
if cd /root/fc && same_demo && manual stop && same_demo; then
  echo 'Same demo still running'
else
  echo 'Stop unconfirmed. Inspect the lab.' >&2
fi
```

Expect “Manual process exited” and “Same demo still running”. Wait for the **first shell** to return to the **Linux lab host**. Only there, check its kernel. If still at the guest prompt or back on the Mac, stop here.

```console
# uname -r
6.8.0-142-generic
```

In the recorded panic above, the host saw one process end with exit code 0.

## How hostbox launches Firecracker in a jail

hostbox does what you just did, inside the jailer, with every setting in one file. [`vm_config`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/firecracker.py) writes the file, [`jailer_args`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/firecracker.py) writes the jailer's command line, and `_launch` runs the steps:

```mermaid
sequenceDiagram
    participant H as hostboxd
    participant J as jailer
    participant F as Firecracker
    participant G as the guest

    H->>H: claim: a uid, the disk, a record on disk
    H->>H: jail: a folder with links to the kernel, the root, and the disk
    H->>J: start it
    J->>J: cgroup, chroot, namespaces, drop to the uid
    J->>F: become Firecracker
    F->>F: read vm.json, load the kernel, seccomp on
    F->>G: KVM_RUN
    G->>G: kernel boots, mounts /dev/vda, runs hostbox-agent
    H->>G: are you there? (every 2 ms, over vsock)
    G-->>H: yes: the machine is running
```

How long each part takes, at the median of six creates in a nested lab like yours ([the runs](/hostbox/perf/#firecracker-nested)):

| Step | ms | What happens |
|---|---|---|
| Accept, disk, claim, jail | 9 | Rows, a copy of a blank disk, a folder of links |
| `jailer` | 20 | Cgroup, chroot, namespaces, and Firecracker's own start |
| `boot` | 71 | The kernel takes about half, and `hostbox-agent`, the program chapter 5 is about, most of the rest |
| `agent` | 4 | The first question over vsock, and the clock |
| The first command | 22 | |
| Everything between | 4 | Database writes and waiting |

About 131 ms, all told, from "make me a computer" to the output of its first command. (Each row is a median of its own, so they add up only roughly.)

## Try it: look at a real one

With a machine named `demo` on Firecracker, the outside of the wall:

```console
# hostbox-lab exec demo -- 'uname -r; cat /proc/1/comm'
6.1.188+
hostbox-agent
# pid=$(pgrep -x firecracker) && [[ $pid =~ ^[0-9]+$ ]] || exit 1
# grep -E "^Uid|NSpid|CapEff|NoNewPrivs|Seccomp:" /proc/$pid/status
Uid:	1075000003	1075000003	1075000003	1075000003
NSpid:	83658	1
CapEff:	0000000000000000
NoNewPrivs:	1
Seccomp:	2
# (group=$(cut -d: -f3 "/proc/${pid:?verify the VMM first}/cgroup") && test -n "$group" && cd "/sys/fs/cgroup$group" && grep . memory.max pids.max cpu.max)
memory.max:603979776
pids.max:64
cpu.max:100000 100000
```

There are the three lines from chapter 2, now on the **VMM**: a uid nobody else has, no powers, no way to gain any, and a filter. It is process 1 of its own namespace. Its memory limit is 576 MiB: the guest's 512, and 64 for Firecracker itself.

And its whole world, the folder it calls `/`:

```console
# ls -lan /var/lib/hostbox/jail/firecracker/*/root
-rw------- 2 1075000003 1075000003 5368709120 Dec 23 16:24 data
drwx------ 3 1075000003 1075000003         62 Dec 23 16:24 dev
srwx------ 1 1075000003 1075000003          0 Dec 23 16:24 fc.sock
-rwx------ 1 1075000003 1075000003    3377624 Dec 23 16:24 firecracker
-rw-r--r-- 2 0          0           634388480 Dec 23 16:23 rootfs
srwx------ 1 1075000003 1075000003          0 Dec 23 16:24 v.sock
-rw------- 1 1075000003 1075000003        899 Dec 23 16:24 vm.json
-rw-r--r-- 2 0          0            16986624 Dec 23 16:23 vmlinux
```

(A few lines are left out, and this machine had the default 5 GiB disk. Yours says 1.) `data` is the machine's disk. `rootfs` and `vmlinux` belong to root: they are links to the template's own files, which every machine shares and none can write. Open `vm.json`. You wrote the first half of it yourself with `put`, and the next three chapters explain the rest.

## The two walls, side by side

| | Container, chapter 2 | MicroVM |
|---|---|---|
| Whose kernel answers a system call? | The host's | The guest's own |
| What the guest can poke at on the host | The hundreds of system calls the filter allows | KVM's exits, and a few virtio devices |
| Memory | Pages of the host's, counted by a cgroup | A fixed range of addresses, behind a second page table |
| Being root inside | Dangerous, so it is taken away | Root over the guest's kernel only. hostbox takes it away all the same |
| If the guest crashes its kernel | That is the host's kernel, so everything stops | One process ends |
| To get out, you need | One bug in the part of Linux the filter allows | A bug in KVM, or one in Firecracker **and then** a way out of its jail |
| Cost of an idle machine | About 7 MiB | About 55 MiB, and a little CPU for its own kernel's timers |
| Needs | Any Linux | `/dev/kvm` |

## Nested virtualization and the 60th microVM

**The sixtieth microVM ended the whole lab.** Tests on a Mac kept killing the virtual machine they ran in, at no fixed point in the code. Counting found it: on the 60th microVM since boot, every time, in nine runs. A guest of three instructions with no Firecracker does it too. The fault is in Apple's hypervisor, one floor below everything in this chapter ([the measurement](/hostbox/spec/hosts/#a-mac-as-a-host)).

| Before | Now |
|---|---|
| The installer picked Firecracker wherever `/dev/kvm` worked | On a Mac it picks Docker, unless you ask with `--runtime firecracker` |
| The limit was a mystery crash | The installer prints it: "This host stops every machine at its 60th microVM start" |

**A boot took a second instead of a tenth.** On a nested host the walk through two page tables becomes a walk through three systems, and the first touch of each page cost 150 µs or more. The `boot` step took about 1,000 ms. Asking for bigger pages made it about 85 ([measured](/hostbox/spec/performance/#guest-memory-on-a-nested-host)). Chapter 7 explains that fix.

Both have one lesson: a virtual machine hides the host from the guest. It doesn't hide the host from *you*.

## Choosing between Firecracker, QEMU and Docker

**Why not QEMU, which everybody has?** It would work. It is also a sound card and a floppy drive, and each is code that reads bytes a hostile guest wrote.

**Why jail the VMM, if KVM is the wall?** Because Firecracker reads the guest's requests, so it is the first thing a hostile guest attacks. The jail makes that bug worth little.

**Why keep Docker at all?** Many servers have no `/dev/kvm`, because they are virtual machines themselves and their host didn't allow a second level. A weaker wall that says so is more useful than none.

**And how sure are we?** The Firecracker wall has been attacked only on Arm, nested on one Mac. The docs call it "designed, not shown" until it has run elsewhere. Chapter 9 says what that means.

## Check yourself

1. A guest program adds up a billion numbers, then prints the result. Which of the two makes the host do more?
2. Somebody controls the guest's whole kernel, and makes its page tables point at a random address. What do they get?
3. Somebody takes over the `firecracker` process of one machine. What stops them from reading another machine's disk?

<details>
<summary>Answers</summary>

1. The printing. The sum runs in guest mode, with little more than a timer to interrupt it. Output goes through a device, and a device is an exit.
2. A page of their own memory, or an exit. The second table decides, and only KVM writes that one.
3. The jail. The process has a uid of its own, no capabilities, and a root folder in which the other disk does not exist. Its seccomp filter also leaves it few system calls to try anything with.

</details>

**Next:** [5. Talking to a guest](/hostbox/guide/05-talking-to-a-guest/): the host can't start a process in there, so how does `hostbox exec` work?
