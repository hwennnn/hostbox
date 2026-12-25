# 10. The host

After a power cut, `hostboxd` failed to start 47 times under systemd. Each time, the daemon read the same empty file and crashed. How could an atomic rename leave an empty file on disk?

Restarting a service and recovering its data are separate jobs. You'll see what a Linux host needs to keep on disk, why a copy of a live SQLite file can miss recent writes, and what you lose if you roll back an upgrade.

**Allow about 15 minutes.** You'll need chapter [3](/hostbox/guide/03-desired-and-actual/) and a fresh Bash with the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it), on any computer. No Linux lab required. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## What has to survive a power cut?

`hostbox up` in a terminal is fine for an afternoon. A host has to survive things nobody is watching:

| It happens | Without a plan |
|---|---|
| You close the terminal | The program ends |
| It crashes at 3 am | It stays down until somebody notices |
| The power goes | A file it was writing is empty, and it can't start again |
| You install version 2, and version 2 is bad | The database is already changed for version 2 |
| The installer is killed half way | Is it installed? Nobody can tell |

The last three are the same question: **what is on the disk if we stop right here?**

## Service supervision and repeatable upgrades

**A supervisor** is a program whose job is to keep other programs running. On most Linux systems it is [systemd](https://www.freedesktop.org/software/systemd/man/latest/systemd.service.html), process 1. You describe a service in a text file, a **unit**: what to start, when, what it may touch, and what to do when it ends.

**Not every ending deserves a restart.** A crash may go away if you try again. A missing config file won't. A good service tells the supervisor which one it was, with its exit code.

**A step is safe to repeat** when doing it twice gives the same result as doing it once. The word is *idempotent*. An installer made of such steps needs no "resume" logic: after any accident, run it again.

**Replace, don't edit.** To change a file safely, write a new one beside it, force it to the disk, and rename it over the old name. A rename is all or nothing, so a reader finds the old file or the new one, never half of one.

**An upgrade is a program change and a data change.** The program is easy to undo: keep the old folder, and point a link back at it. The data is hard. Once a database has its new shape, the old program can't read it. So you need a copy from before.

## Try it: kill the daemon

Use a fresh Bash with the [chapter 1 setup](/hostbox/guide/01-one-machines-life/#try-it). Keep it open through the backup exercise.

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ hostbox-lab create --name first
first running
$ lab-crash
$ test -z "$LAB" && echo stopped
stopped
```

`kill -9` gives a program no chance to tidy up. If the CLI cannot reach a selected lab address, it prints this hint on stderr.

```text
next: check the selected host and its address with hostbox hosts ls
```

Now be the supervisor:

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ hostbox-lab ls
NAME   STATE    TEMPLATE   VCPUS  MEM MIB  DISK GIB  ID
first  running  base@fake  1      512      5         m_01mah1s3bh60bgnx8v341yd736
```

The new `hostboxd` read its database, asked the runtime what exists, and found that both agree. On a real host the guest is a separate process, so it doesn't notice. (The fake runtime keeps its pretend guests in a file.)

## Try it: a backup that loses a row

Leave it running. Make a second machine and keep its ID. Stop if creation fails. Then back the database up in two ways: a plain file copy, and SQLite's own backup.

```console
$ second_id=$(reply=$(hostbox-lab create --name second --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))')
$ cp "$LAB_DIR/hostbox.sqlite3" "$LAB_DIR/copied.sqlite3"
$ (cd "$LAB_DIR" && sqlite3 hostbox.sqlite3 ".backup backup.sqlite3")
$ sqlite3 "$LAB_DIR/copied.sqlite3" "select name from machines"
first
$ sqlite3 "$LAB_DIR/backup.sqlite3" "select name from machines"
first
second
```

The copy is a valid database, with no error, and it is **missing a machine**. Look beside the file:

```console
$ ls -l "$LAB_DIR" | grep hostbox.sqlite3 | awk '{print $5, $NF}'
200704 hostbox.sqlite3
32768 hostbox.sqlite3-shm
193672 hostbox.sqlite3-wal
0 hostbox.sqlite3.open-lock
```

New rows go to the `-wal` file first (a [write-ahead log](https://sqlite.org/wal.html)) and are folded into the main file later. `cp` took only the main file. That is why an upgrade uses the backup API, and then checks the result.

**Now see what going back would cost.** Pretend `backup.sqlite3` was taken by an upgrade. Since then, somebody deleted one machine and made another:

```console
$ test -n "${second_id:-}" && hostbox-lab rm --host . "$second_id" --yes
second deleted
$ hostbox-lab create --name third
third running
```

Save this as `undo.py` in the directory printed by the setup. It calls the function a rollback uses to warn you:

```python
from pathlib import Path
from hostbox.host import undo

folder = Path(__file__).parent
now, backup = folder / "hostbox.sqlite3", folder / "backup.sqlite3"
print(*undo.notice("0.1.0", undo.read(now, backup)), sep="\n")
```

```console
$ uv run python "$LAB_DIR/undo.py"
The rollback to 0.1.0 restores the database as it was before the upgrade, and undoes these changes made since:
  Machines made since, which leave the list and leave their disks as orphans (1): third (m_01mah1s98d3fc97q0bsag3gjq8)
  Machines deleted since, which come back with no disk (1): second (m_01mah1s910f7dac5jt3jd0mnxe)
```

A rollback is time travel for the database and not for the disks. That is honest, and it is why you roll back soon or not at all.

**Last, an ending that deserves no restart.** Make the database look as if a newer hostbox wrote it. Run the whole block in the setup shell. Only a successful shutdown allows the edit. Only the expected refusal from the foreground process triggers cleanup. Then exit Bash.

```console
$ lab-stop && sqlite3 "$LAB_DIR/hostbox.sqlite3" "update meta set schema_version = 99" && {
    "${lab_env[@]}" .venv/bin/hostbox up --runtime fake
    result=$?
    echo "exit $result"
    test "$result" = 78 && rm -rf -- "${LAB_DIR:?}"
  }
hostboxd stopped.
hostbox: /tmp/hostbox.EXAMPLE1/hostbox.sqlite3 has schema 99, newer than this release's 10: install the newer release again, then sudo hostbox host upgrade --rollback if this one is wanted, which puts back the database from before the upgrade
exit 78
```

It refuses, says why, and exits 78, which by an old Unix convention means "the configuration is wrong". Remember it for the next section.

## Installation, restart and rollback on a host

**The install** is a short shell script that checks the release and hands over to [Python](https://github.com/hwennnn/hostbox/blob/main/hostbox/host/install.py). In the lab, on Firecracker, it took 27 seconds and ended like this (some lines cut):

```text
hostbox: running the self-test took 1 s
Self-test passed: a new machine ran uname -a, and is deleted.
Pool: up to 11 machines at once, 6144 MiB of memory, a cap of 24 vCPUs on 3 CPUs, 8 GiB for all disks and snapshots.
Isolation: virtual machine.
```

"Installed" means a real machine was made, ran a command, and was deleted. It also tells you which wall you got. One CPU and part of the memory stay out of the pool, so the host itself can always breathe.

<details>
<summary>Try it: how big would the pool be on another host?</summary>

The size comes from [a pure function](https://github.com/hwennnn/hostbox/blob/main/hostbox/host/plan.py), so you can ask it about a host you don't have. This one has 16 GiB, 8 CPUs, and 240 GiB free:

```console
$ uv run python -c "
from hostbox.host.plan import pool_line, size_pool
print(pool_line(size_pool(16384, 15300, 8, 240, overhead_mib=7)))"
up to 22 machines at once, 11776 MiB of memory, a cap of 56 vCPUs on 7 CPUs shared with the host, 114 GiB for all disks and snapshots
```

</details>

**The unit file** is made by [`render_units`](https://github.com/hwennnn/hostbox/blob/main/hostbox/host/units.py). Five of its lines carry most of the ideas:

| Line | What it means |
|---|---|
| `Restart=on-failure` and `RestartSec=2` | After a crash, start again in 2 seconds |
| `RestartPreventExitStatus=78` | After a refusal, don't. Only the owner can fix it |
| `KillMode=process` | Stopping the service ends `hostboxd` alone, not the processes it started |
| `RequiresMountsFor=/var/lib/hostbox` | Never start on the empty folder under a disk that isn't mounted yet |
| `ProtectSystem=strict`, `CapabilityBoundingSet=…` | It is root, with what it doesn't need taken away, as in [chapter 2](/hostbox/guide/02-what-a-container-is/). It is still very powerful: it can make a machine of any kind |

**An upgrade** changes no data until a copy of it is safe:

```mermaid
flowchart TD
    A[unpack 0.2.0 beside 0.1.0] --> B[stop hostboxd<br/>guests keep running]
    B --> C[back up the database<br/>and the generated files]
    C --> D[change the schema<br/>in one transaction]
    D --> E[move the link to 0.2.0]
    E --> F[start hostboxd, run the self-test]
    A -. fails .-> O[0.1.0 runs on]
    C -. fails .-> O
    D -. fails .-> O
    F -. fails .-> R[run it again to finish,<br/>or --rollback]
```

Before the stop, it writes a small file, `upgrading.json`, with both versions. If the upgrade dies, that note is how `hostbox host status` knows to say "this did not finish". [`upgrade` and `rollback`](https://github.com/hwennnn/hostbox/blob/main/hostbox/host/install.py) are worth reading in full: the order of the lines is the design.

Is that order right? A test kills the upgrade at eight points, and after each one tries both ways out. It uses a pretend host, so it runs anywhere:

```console
$ uv run pytest -q tests/host/test_upgrade_killed.py | tail -1
25 passed in 5.64s
```

**After a reboot**, every guest is gone and every disk is still there. Until `hostboxd` has compared the two once, it holds back requests, so you normally never hear "running" about a guest that died with the host. Then:

| The machine was | After the reboot |
|---|---|
| `running` | `stopped`, disk kept, `lastError` says why |
| `running`, made with `--start-on-boot` | Started again, if there is a free slot |
| `suspended` | Still suspended. Its memory is a file |
| `stopped` | `stopped` |

And if `hostboxd` never comes back? Process 1 in each guest watches a file that `hostboxd` touches. After five minutes with no touch, the guest shuts itself down. Nothing runs on with nobody in charge.

**On a Mac** there are no namespaces and no KVM. So hostbox makes one Linux virtual machine and installs itself inside it, as on any server. None of the Mac's folders are visible in it. Two things differ:

- **Docker is the default there**, even on a Mac that can nest virtual machines. Apple's hypervisor ends the whole Linux machine at its 60th microVM after a boot ([the measurement](/hostbox/spec/hosts/#a-mac-as-a-host)).
- **Staying up is opt-in.** `hostbox up --at-login` adds a login item that restarts the virtual machine and stops the Mac from sleeping when idle. A laptop with a closed lid still sleeps.

## An empty file and an incompatible snapshot

**One empty file kept a host down for good.** The power went while a small record of one machine was being written. The code did write a new file and rename it, but it never forced the content to the disk. After the power cut the name was there and the content was not: zero bytes. Every start of `hostboxd` read that file and crashed. systemd did its job and started it again. The count was 47 failed starts when a person looked, and one bad record had taken down every machine.

| Before | Now |
|---|---|
| Write, rename | Write, **sync the file**, rename, **sync the folder**. It costs 1.7 ms instead of 0.03 |
| A record that can't be read stops everything | That one machine counts as gone, its disk is kept, and the journal (the log systemd keeps) names the file |
| Every exit is restarted every 2 seconds | Exit 78 is left alone. The reason is in the journal once, not hundreds of times |

**The first real upgrade broke old snapshots.** Unit tests for the upgrade were green. Then a script upgraded a real install with machines on it, and a snapshot made before could not be restored: `template base@55e25641a9b2 is not on this host`. The file was there. The code listed only the *newest* version of each template. A pretend host only has the surprises you thought of.

In the last of those rehearsals, on Firecracker, the API was silent for 1.2 to 1.5 seconds, and a process started in a guest before the upgrade was still running after it.

## Trade-offs in deployment and database migration

**Why not run `hostboxd` in a container, like everything else?** It has to mount disks, make network namespaces, and start virtual machines. A container that may do all that is root on the host with a longer name, and it would also depend on the engine it is there to manage. A unit file can take rights away too, without that knot.

**Why not write "down" migrations, and undo the schema?** A down migration is code that runs only on your worst day, so it is the least tested code you own. A backup from one minute before is dull and complete. The price is what you saw: changes made since are lost, so the tool lists them and asks.

**Why not upgrade by itself?** An owner's machines are running. hostbox lets the owner pick the minute. (Ubuntu doesn't: its automatic updates can restart `hostboxd` on their own. Guests survive it, open connections don't. [`doctor` tells you](/hostbox/spec/hosts/#updates-that-restart-hostboxd).)

## Check yourself

1. Why does `hostboxd` exit with 78 for a broken config and with 1 when Docker is not answering?
2. An upgrade dies just after the schema changed. Why can't the old version simply be started again, and what are the two ways out?
3. A file was replaced with "write a new file, rename". Power fails. How can the file still be empty?

<details>
<summary>Answers</summary>

1. Docker may answer in a moment, so systemd should try again. A broken config stays broken until a person changes it, and restarting only fills the journal.
2. The database now has a schema the old version refuses to open. Run the upgrade again to finish it, or `--rollback`, which puts back the copy from before.
3. The rename reached the disk before the content did. The content must be synced before the rename, and the folder after it.

</details>

**Next:** [11. The desktop](/hostbox/guide/11-the-desktop/): what happens when a machine has a screen, and a person and an agent both want the mouse.
