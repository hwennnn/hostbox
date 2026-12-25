# 2. What a container really is

Inside the container, the shell has process ID 1. From the host, you can see that same shell under a different number. How can one process have two IDs?

Linux lets each process see a different set of resources. You'll build a container by hand, then inspect one that Docker started for hostbox to see which settings limit what it can see, use and do.

**Allow about 15 minutes.** You'll need [chapter 1](/hostbox/guide/01-one-machines-life/) and a [disposable Linux lab](/hostbox/how-to/make-a-lab/). Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## What a process inherits from your account

If you run unfamiliar code under your own account, it can inherit access to much of your environment.

| It can | Because |
|---|---|
| See and signal other processes you own | They share a process namespace and user ID |
| Read files your account can access | It uses your permissions |
| Use all the memory | Nobody set a limit |
| Attempt sensitive system calls | Without a filter, the kernel receives the calls and checks permissions |

A container uses the host kernel to limit that access. Which settings would you need to change?

## Namespaces, cgroups and system calls

| The question | The kernel feature | In one line |
|---|---|---|
| What can it **see**? | Namespaces, and a file tree of its own | A private view of processes and files |
| How much can it **use**? | Cgroups | Resource limits |
| What may it **ask for**? | Capabilities, seccomp, and `no_new_privs` | Privilege and system call restrictions |

**Namespaces: what it sees.** A [namespace](https://man7.org/linux/man-pages/man7/namespaces.7.html) gives a process its own copy of something that is normally global. In a new PID namespace, your process is number 1. In a new network namespace, there is one network card, `lo`, and it is off. There are namespaces for mounts, host names, users, and more, and each can be used alone.

**Overlay filesystems: a cheap file tree.** Copying 650 MB for each machine would be slow. An [overlay](https://docs.kernel.org/filesystems/overlayfs.html) stacks two folders: a lower one that is only read, and an upper one that takes every change. Read a file, and you see the lower one. Change it, and the kernel copies it up first. Delete it, and a marker in the upper folder hides it.

**Cgroups: how much it uses.** A [cgroup](https://docs.kernel.org/admin-guide/cgroup-v2.html) is a group of processes with shared limits. You set them by writing to files, such as `memory.max`. Go over the memory limit, and the kernel kills something **in that group**, not elsewhere.

**Capabilities: root, cut into pieces.** Being root is about 40 separate powers, such as mounting disks or changing the clock. [Each is a bit](https://man7.org/linux/man-pages/man7/capabilities.7.html), and a process can have none of them.

**Seccomp: which system calls.** Even with no powers, a process can call into hundreds of kernel functions, and any may have a bug. [Seccomp](https://docs.kernel.org/userspace-api/seccomp_filter.html) filters the calls themselves. Docker's [default filter](https://docs.docker.com/engine/security/seccomp/) blocks around 44 of the 300 or more.

**`no_new_privs`: no way back up.** Some programs, such as `sudo`, give power to whoever runs them. [One flag](https://docs.kernel.org/userspace-api/no_new_privs.html) switches that off, for a process and all its children.

## Try it: build one by hand

In the Docker lab, note your ordinary login with `id -un`. Run `sudo -i` for this section only. After cleaning up, type `exit` once to return to that login. First, a file tree: unpack an image as the lower folder, and stack an empty one on top:

```console
# mkdir -p box/lower box/upper box/work box/merged
# docker create --name src debian:trixie-slim true
# docker export src | tar -x -C box/lower && docker rm src
# mount -t overlay overlay -o lowerdir=box/lower,upperdir=box/upper,workdir=box/work box/merged
```

Put this in `enter.sh`. It is what the "container" will do:

```sh
hostname box
mount -t proc proc /root/box/merged/proc
exec chroot /root/box/merged bash -c '
hostname; echo "I am process $$"; id -u
ls -d /proc/[0-9]* | wc -l
tail -n +3 /proc/net/dev
echo hello > /etc/made-here; rm /etc/debian_version
grep -E "CapEff|NoNewPrivs|Seccomp:" /proc/self/status'
```

Now run it with five new namespaces. No Docker is involved from here on:

```console
# unshare --pid --fork --mount --uts --ipc --net bash enter.sh
box
I am process 1
0
3
    lo:       0       0    0    0    0     0          0         0        0       0    0    0    0     0       0          0
CapEff:	000001ffffffffff
NoNewPrivs:	0
Seccomp:	0
```

It has its own name. It is process 1, and it sees 3 processes and one dead network card. That is a container. (Docker swaps the root with `pivot_root` where this uses `chroot`, which is easier to escape. The idea is the same.)

**And now the trap.** Read the last three lines again. `CapEff` is all ones: this process has every power of root. `Seccomp: 0` means no filter. It *looks* shut in, and nothing stops it from mounting your real disk. **Namespaces are a view, not a wall.** Remember these three lines.

**See the overlay's work.** The new file is on top, the deleted one is a marker with device number `0, 0`, and the image below never changed:

```console
# ls -l box/upper/etc
total 4
c--------- 2 root root 0, 0 Dec 23 16:02 debian_version
-rw-r--r-- 1 root root    6 Dec 23 16:02 made-here
# ls box/lower/etc/debian_version box/lower/etc/made-here
ls: cannot access 'box/lower/etc/made-here': No such file or directory
box/lower/etc/debian_version
```

**Try a memory limit.** Each cgroup has a directory of settings. Set the limit to 50 MB and ask for 200 MB.

```console
# mkdir /sys/fs/cgroup/box
# echo 50M > /sys/fs/cgroup/box/memory.max; echo 0 > /sys/fs/cgroup/box/memory.swap.max
# bash -c 'echo $$ > /sys/fs/cgroup/box/cgroup.procs; exec python3 -c "x = bytearray(200 * 1024 * 1024)"'
Killed
# grep oom_kill /sys/fs/cgroup/box/memory.events
oom_kill 1
# umount box/merged && rmdir /sys/fs/cgroup/box && rm -r box
# exit
```

## How hostbox configures Docker containers

On Docker, all of it is one function: [`create_body`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/docker.py) builds the request that makes each container.

```mermaid
flowchart TB
    subgraph host[The host's one kernel]
        subgraph slice["cgroups: 512 MiB, no swap, 1 CPU, 512 processes"]
            subgraph ns["namespaces: own pid, mnt, net, ipc, uts, cgroup"]
                I["hostbox-init, process 1"]
                A["the agent's commands"]
            end
        end
        F["seccomp filter, no capabilities, no_new_privs"]
    end
    A -->|every system call| F
    R["/ : the image, read-only"] --> ns
    D["/data : the machine's disk"] --> ns
    T["/tmp, /run : memory, gone at the stop"] --> ns
```

| Setting | What it stops |
|---|---|
| `CapDrop: ALL` | Every power of root, even for a process that becomes root |
| `no-new-privileges` | `sudo` and its relatives |
| The engine's default seccomp filter | Rare and risky system calls |
| `ReadonlyRootfs` | Any write outside `/data` and a few small folders in memory |
| `Memory`, equal to `MemorySwap` | Using more memory, or hiding it in swap |
| `PidsLimit: 512` | A fork bomb |
| `Tmpfs` with sizes | Filling memory through `/tmp` |
| `NetworkMode: none` | All network, unless you asked for an allowlist |

**What is missing: the user namespace.** It can make "root in the container" mean "nobody on the host". Docker offers it as [one mapping for all containers](https://docs.docker.com/engine/security/userns-remap/), so two machines would still share one identity. hostbox gives each machine its own range of real host uids instead, and never runs a guest as root ([`uid_claims.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/uid_claims.py)).

**Three users, not one.** `agent` runs your commands, `init` runs process 1, and `desktop` runs the screen. A command an agent runs cannot kill the process that keeps its machine alive.

## Try it: look at a real one

At the `$` prompt inside the Docker lab, confirm `id -un` shows the original non-root login. If still in the `sudo -i` shell, type `exit` once and check again. Stop if you left the lab. Use the `demo` you created there. A container is a process, so find it from the host:

```console
$ id=$(hostbox-lab get demo | awk '/^id:/{print $2}')
$ pid=$(sudo docker inspect -f '{{.State.Pid}}' hostbox-$id)
$ for n in pid mnt net user; do echo "$n  host $(sudo readlink /proc/1/ns/$n)  guest $(sudo readlink /proc/$pid/ns/$n)"; done
pid  host pid:[4026531836]  guest pid:[4026532339]
mnt  host mnt:[4026531841]  guest mnt:[4026532336]
net  host net:[4026531840]  guest net:[4026532341]
user  host user:[4026531837]  guest user:[4026531837]
$ sudo grep -E "^Uid|CapEff|NoNewPrivs|Seccomp:" /proc/$pid/status
Uid:	201001	201001	201001	201001
CapEff:	0000000000000000
NoNewPrivs:	1
Seccomp:	2
```

Different numbers mean different namespaces. The `user` line has the same number twice: there is the missing user namespace.

Now try the things from the table, from inside:

```console
$ hostbox-lab exec demo -- 'whoami; id -u'
agent
201000
$ hostbox-lab exec demo -- 'touch /etc/x'
touch: cannot touch '/etc/x': Read-only file system
$ hostbox-lab exec demo -- 'mount -t tmpfs none /mnt'
mount: /mnt: must be superuser to use mount.
       dmesg(1) may have more information after failed mount system call.
$ hostbox-lab exec demo -- 'unshare --user true'
unshare: unshare failed: Operation not permitted
$ hostbox-lab exec demo -- 'python3 -c "x = bytearray(700 * 1024 * 1024)"'; echo "exit $?"
exit 137
$ hostbox-lab exec demo -- echo still here
still here
```

`137` is 128 plus 9, the kill signal. The kernel ended that one command, and the machine never noticed.

**And see what leaks.** The limit is real, and the view of memory is not. This host has 4 GB, and the guest can tell:

```console
$ hostbox-lab exec demo -- 'grep MemTotal /proc/meminfo; cat /sys/fs/cgroup/memory.max; uname -r'
MemTotal:        3997920 kB
536870912
6.8.0-142-generic
$ uname -r
6.8.0-142-generic
$ hostbox-lab exec demo -- 'df -h /data'
Filesystem      Size  Used Avail Use% Mounted on
overlay          19G  3.6G   15G  20% /data
```

This machine asked for a 5 GiB disk, and `df` offers it the whole host. In the lab, disk size is a wish. On an install, the disk pool makes it a limit.

Now compare the three lines with your hand-made one:

| | By hand | hostbox |
|---|---|---|
| `CapEff` | `000001ffffffffff`, every power | `0000000000000000`, none |
| `NoNewPrivs` | 0 | 1 |
| `Seccomp` | 0, no filter | 2, a filter |

## Disk quotas and shared user IDs

**An image could bypass the disk quota.** An image can declare `VOLUME /spill`. Docker then makes a writable folder there **on the host's own disk**, with no size limit, for every container.

hostbox had set a limit on everything it knew about, and had never looked at what the image asked for. A template with one such line gave its machines an endless disk, and left a new nameless volume behind at every start.

| Before | Now |
|---|---|
| The image's volumes are honoured | Each is covered with a 64 MB folder in memory, by [`cover`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/docker.py) |
| The image's health check runs in the guest | Switched off |

**Two strangers shared one ration.** Some kernel limits count per *user*, not per container. In a test, one container opened 8,192 inotify handles as uid 1000. A second container, fully separate and also uid 1000, could then open none. A third, as uid 2000, was fine ([measured](/hostbox/spec/isolation/#what-was-measured-and-what-was-not)). That is why each machine has uids of its own.

Both have one lesson: a container is as closed as the list of things somebody remembered.

## When is a container enough?

**Why not run as root inside, as most images do?** Because without a user namespace, root in the container *is* root on the host, minus whatever was taken away. If one thing was forgotten, uid 0 is the worst user to be.

**Why hand Docker the job, when `unshare` is one line?** The hand-made one is a few lines and wide open. Docker's defaults are years of other people's forgotten cases.

**Why is this still not enough for hostile code?** Look at `uname -r` above. Both sides print the same kernel. All three kinds of refusal are enforced by one program of tens of millions of lines, which the guest talks to directly. One bug in the part it may still call, and the walls are gone together. So hostbox says it plainly: on Docker, run only code you would run on that host as an unprivileged user.

## Check yourself

1. A process has its own PID, mount, and network namespaces, and `CapEff` is all ones. Is it contained?
2. A guest allocates 700 MB in a 512 MiB machine. What dies, and what survives?
3. Two machines have separate namespaces and separate cgroups. How could one still starve the other, and what does hostbox do about it?

<details>
<summary>Answers</summary>

1. No. It has a private view and all of root's powers. It can mount the host's disk.
2. The process that asked, or another in the same cgroup. The machine keeps running, as `still here` shows, and so do its neighbours.
3. Through a kernel counter kept per user, if they ran as the same uid. Each machine gets its own uids.

</details>

**Next:** [3. Desired and actual](/hostbox/guide/03-desired-and-actual/): who starts all these containers, and what happens when that program dies.
