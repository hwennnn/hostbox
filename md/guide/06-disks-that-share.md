# 6. Disks that share

In the lab, copying a 605 MB disk image took 553 milliseconds. A second copy took 2 milliseconds, and the filesystem reported no change in space used. What happens if you overwrite one block in the second copy?

You can see the answer in the filesystem's list of blocks. You'll use it to check which parts of the two files still share storage, then see how hostbox takes a snapshot of a machine's disk.

**Allow about 12 minutes.** You'll need [chapter 4](/hostbox/guide/04-what-a-microvm-is/) and the same Firecracker lab. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## The storage cost of ten machines

Each machine needs an operating system and a disk of its own. Say an image is 650 MB and a disk is 5 GiB. Ten machines, done the simple way:

| | The simple way |
|---|---|
| Ten copies of the image | 6.5 GB, and seconds of copying for each create |
| Ten disks | 50 GiB reserved before anyone writes a file |
| One snapshot of each | 50 GiB more |

A create should take about a tenth of a second. So nearly all of that copying must not happen.

## Sparse files, shared blocks and copy-on-write

**1. Share what nobody may change.** The image is read-only, so one copy serves every machine. On Docker this is the overlay from chapter 2. For a microVM, one file is given to all of them as `/dev/vda`.

**2. Leave holes.** A file has a size, and it has blocks. They are different numbers. Tell Linux that a file is 5 GiB long and write nothing: it is 5 GiB long and takes no space. The missing parts are **holes**, and they read as zeros. That is a [sparse file](https://man7.org/linux/man-pages/man2/lseek.2.html).

**3. Share blocks until one side writes.** Some filesystems, XFS among them, can make a copy that points at the same blocks as the original. This is a [reflink](https://man7.org/linux/man-pages/man2/ioctl_ficlonerange.2.html). It is a full copy to anyone who reads it. When one side writes, only that block is copied first. That is **copy-on-write**.

**4. Prepare a blank once.** An empty disk still needs a filesystem on it. Make one, keep it, and copy only the parts of it that are not zero.

## Try it: copy 605 MB in 2 milliseconds

In a fresh root Bash in the Firecracker lab, keep this shell for both exercises. Stop on any failure. `/var/lib/hostbox` is hostbox's own filesystem, XFS, so work in a folder there. First a hole:

```console
# unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT || exit 1
# hostbox-lab status --host . || exit 1
# work=$(mktemp -d /var/lib/hostbox/try.XXXXXXXX) && cd "$work" || exit 1
# truncate -s 5G empty.img; ls -lsh empty.img
0 -rw-r--r-- 1 root root 5.0G Dec 23 16:27 empty.img
```

The first column is what the file **takes**. The one before the date is what it **claims**. Zero, and 5 GB.

Now copy the image twice, the slow way and the shared way, and ask the filesystem how full it is each time:

```console
# used() { sync; df --output=used -m . | tail -1; }
# img=$(ls /var/lib/hostbox/templates/base-*.ext4); used
  973
# time cp --reflink=never $img full.ext4; used
real	0m0.553s
 1578
# time cp --reflink=always $img copy.ext4; used
real	0m0.002s
 1578
```

The second copy took 2 ms and no space. `filefrag` shows where the blocks are:

```console
# filefrag -v copy.ext4
 ext:     logical_offset:        physical_offset: length:   expected: flags:
   0:        0..  154879:       4317..    159196: 154880:             last,shared,eof
```

One long run of blocks, marked `shared`. Now change 4 KB in the middle, and look again:

```console
# dd if=/dev/urandom of=copy.ext4 bs=4K count=1 seek=1000 conv=notrunc status=none; sync
# filefrag -v copy.ext4
 ext:     logical_offset:        physical_offset: length:   expected: flags:
   0:        0..     999:       4317..      5316:   1000:             shared
   1:     1000..    1000:     875810..    875810:      1:       5317:
   2:     1001..  154879:       5318..    159196: 153879:     875811: last,shared,eof
# cd .. && rm -- "$work"/{empty.img,full.ext4,copy.ext4} && rmdir "$work"
```

That middle line is copy-on-write, caught in the act: one block has moved to a place of its own, and 154,879 are still shared.

## From a base image to a snapshot

```mermaid
flowchart LR
    T["templates/base-….ext4<br/>605 MB, read-only"] -->|"hard link: same file"| A["/dev/vda<br/>of every machine"]
    B["blank/1.ext4<br/>an empty filesystem"] -->|"copy without the zeros"| D["disks/m_….ext4<br/>/dev/vdb, mounted at /data"]
    D -->|"reflink, machine stopped"| S["snapshots/sn_….ext4"]
    S -->|"reflink"| D2["disks/ of a new machine"]
```

All of it is in [`firecracker.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/firecracker.py):

| The job | The function | The trick |
|---|---|---|
| The root disk | `_fill` | A hard link into the jail. Not even a new file, only a second name |
| A new data disk | `_blank`, `_make_disk` | Runs `mkfs` once for each size, then copies the blank and skips its zeros. `mkfs` really wrote those: a 1 GiB blank takes 33 MB, and a disk made from it 724 KB |
| A snapshot | `_keep_snapshot` | `cp --reflink=auto --sparse=auto`, with the machine stopped |
| A machine from a snapshot | `_make_disk` | The same copy, the other way |

**A copy is whole or it is absent.** Each one is written under a `.tmp` name, flushed to disk, and only then renamed. A crash halfway leaves a `.tmp` that nobody will take for a disk.

**The host never opens a guest's filesystem.** If a new machine asks for a bigger disk than its snapshot had, the host only makes the *file* longer. The guest's own process 1 grows the filesystem inside ([`growData`](https://github.com/hwennnn/hostbox/blob/main/agent/guest_linux.go)). A filesystem is a complicated structure, and this one was written by somebody you don't trust. A bug in the code that reads it would be a bug in *your* kernel. Let a kernel you can afford to lose read it.

**On Docker** the pieces differ: the image is the shared overlay layer, and a disk is a folder with [an XFS quota](https://man7.org/linux/man-pages/man8/xfs_quota.8.html) on it. The ideas are the same, and [the spec](/hostbox/spec/runtime/) has the rules.

## Try it: snapshot a real machine

Use only the disposable `demo` you created for this lab, with a 1 GiB disk. Continue to the deletion exercise only if this shell created `big` successfully. Write 100 MB, stop it, and take a snapshot. Keep the snapshot and machine IDs from the responses. Stop if either command fails. The original timings below exclude the added JSON processing. `D` is the install's folder, and `used` is from above:

```console
# unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT || exit 1
# cd /var/lib/hostbox || exit 1
# installs=("$PWD"/installs/*/); D=${installs[0]}
# [[ ${#installs[@]} == 1 && -d $D ]] || exit 1
# demo_id=$(hostbox-lab get --host . demo --json | jq -er '.id | select(startswith("m_"))') || exit 1
# hostbox-lab exec --host . "${demo_id:?check demo first}" -- 'set -C; head -c 100M /dev/urandom > /data/home/big && sync' || exit 1
# hostbox-lab stop --host . "${demo_id:?check demo first}" && used || exit 1
demo stopped
 1075
# time before_id=$(reply=$(hostbox-lab snapshot save "${demo_id:?check demo first}" --name before --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("sn_"))') && used
real	0m0.052s
 1075
# ls -lsh $D/disks $D/snapshots
102M -rw------- 1 root root 1.0G Dec 23 16:27 m_01mah076f8h103g542fnmsfy3c.ext4
101M -rw------- 1 root root 1.0G Dec 23 16:27 sn_01mah077qzmb13rwavhkykzhyn.ext4
```

(I cut a few lines.) `ls` counts about 101 MB for each file. The filesystem did not grow. **Shared blocks are counted once by `df` and every time by `ls`**, so don't add up the `ls` column.

Then a second machine from that snapshot, running, in a quarter of a second:

```console
# time twin_id=$(reply=$(hostbox-lab create --name twin --snapshot "${before_id:?save first}" --disk-gib 1 --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))') && used
real	0m0.244s
 1076
# hostbox-lab exec --host . "${twin_id:?create twin first}" -- 'set -C; echo mine > /data/home/twin-note && sync && ls -1 /data/home'
big
note
twin-note
# hostbox-lab start --host . "${demo_id:?check demo first}" && hostbox-lab exec --host . "${demo_id:?check demo first}" -- 'ls -1 /data/home'
demo running
big
note
```

Both machines have `big`. If you pushed `note` in chapter 5, both have it too, as shown above. If you skipped that step, you won't see `note` in either listing. Only `twin` has `twin-note`. (`hostbox fork` is these steps in one, and needs a stopped machine too.) Clean up, since the next chapter looks at `demo` alone:

```console
# test -n "${before_id:-}" && hostbox-lab snapshot rm --host . "$before_id" --yes
sn_… deleted
# test -n "${twin_id:-}" && hostbox-lab rm --host . "$twin_id" --yes
twin deleted
```

## Where did the extra disk space go?

**3.3 MB written for every machine, by nobody.** One machine that lived 50 seconds wrote 4,283 KiB to the disk, and the same one deleted at once wrote about 490. The jailer copies the `firecracker` program into each jail, so that no two microVMs share its pages. The copy crossed from one filesystem to another, so it had to be a real one.

| Before | Now |
|---|---|
| The program lived in `/opt`, on another filesystem | hostboxd keeps a copy beside the jails, on the XFS pool |
| Each launch wrote 3.3 MB | The jailer's copy is a reflink ([`_beside_jails`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/firecracker.py)) |

Nothing about the copying changed. Only *where from* did: **a reflink works only inside one filesystem.**

**Deleting a file in a guest gives the host nothing back.** This one is still so. Watch both sides:

```console
# f=$D/disks/${demo_id:?check demo first}.ext4
# hostbox-lab exec --host . "${demo_id:?check demo first}" -- 'df -m --output=used /data | tail -1'; du -m $f | cut -f1
  101
102
# hostbox-lab exec --host . "${demo_id:?check demo first}" -- 'rm /data/home/big; sync'
# hostbox-lab exec --host . "${demo_id:?check demo first}" -- 'df -m --output=used /data | tail -1'; du -m $f | cut -f1
    1
102
```

The guest's filesystem marked the blocks free, in its own notes. A real disk can be told ("discard" or TRIM), and this virtual one doesn't offer that: `/sys/block/vdb/queue/discard_max_bytes` is 0 in the guest. The guest will use the blocks again, and the host won't get them until the machine is deleted. A disk file only grows, up to its size. Chapter 7 has the same problem with memory, and there it is solved.

**The budget counts promises.** I first made `demo` with the default 5 GiB. It had written 104 MB, and it could not be forked in this lab:

```text
hostbox: the disk budget is spent: disks and snapshots hold 5 GiB of 8 GiB, and this needs 5 GiB more
```

It looks silly, and it is on purpose. Every machine may fill the disk it was promised, so hostbox never promises more than it has. That is why this guide uses `--disk-gib 1`.

## Choosing a disk format and a snapshot policy

**Why not overlay, as for containers?** Overlay shares *files* between folders. A microVM doesn't want a folder. It wants a disk, so the sharing has to happen under it, in blocks.

**Why not a disk format made for this, such as [qcow2](https://www.qemu.org/docs/master/system/images.html)?** It keeps its own map of blocks, inside the file, and the VMM must read that map. Firecracker reads plain files only, and lets the host's filesystem do the clever part.

**Why must the machine be stopped?** A running guest has writes in its memory that the disk hasn't seen. A copy taken then is a disk after a power cut. Usually it can be repaired. "Usually" is not what you want from a backup.

**What it costs.** It depends on XFS. On a filesystem without reflinks the same `cp` still works, and copies every byte.

## Check yourself

1. `ls -l` says a disk is 5 GB, and `ls -s` says 3 MB. Which one fills your host?
2. A snapshot shares all its blocks with a disk. You delete the disk. Is the snapshot damaged?
3. Ten machines run from the same `base`. One of them becomes root and writes to `/dev/vda`. What do the other nine see?

<details>
<summary>Answers</summary>

1. The 3 MB. The 5 GB is how large it may become, and what the budget counts.
2. No. The filesystem counts how many files use each block, and frees it when the last one goes.
3. Nothing. Firecracker opened that file read-only, so the write fails. The file also belongs to the host's root, not to the machine's uid.

</details>

**Next:** [7. Memory, sleep, and waking up](/hostbox/guide/07-memory-sleep-and-waking-up/): the same idea, for the thing that runs out first.
