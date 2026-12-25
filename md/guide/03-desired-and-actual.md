# 3. Desired and actual

Four machines are running. A fifth is waiting for memory when `hostboxd` crashes. Who remembers that the fifth machine was next?

The queue is in SQLite. When the daemon restarts, it compares the requests on disk with the machines it can find on the host. You'll interrupt the daemon and watch it pick up the same request.

**Allow about 14 minutes.** You'll need [chapter 1](/hostbox/guide/01-one-machines-life/), and the last exercise uses the lab from [chapter 2](/hostbox/guide/02-what-a-container-is/). Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## When the database and the host disagree

To start a machine, hostbox does several things in order: make a disk, reserve memory, start a container, write down that it runs. Power can fail between any two.

The dangerous cases are the ones where the world and the database disagree:

| Crash | What the database says | What the host has |
|---|---|---|
| After the container starts, before that is written | "Not running" | A container nobody knows about, using memory |
| Someone runs `docker rm -f` | "Running" | Nothing |
| The host reboots | "Running", for every machine | Nothing at all |

A script that runs the steps from top to bottom cannot fix these. It does not know where it was.

## Reconciling desired and actual state

A recipe says "do step 1, then step 2". If you walk away, the meal is half cooked.

A thermostat has one number you set and one number it reads. It does not care how the room got cold. Every minute it compares the two, and acts.

| | A recipe | A thermostat |
|---|---|---|
| Remembers | Which step it is on | Nothing |
| After a crash | Someone must work out what happened | It looks again |
| A surprise from outside | Not in the script | One more difference to close |

This is called **reconciling**: driving actual state toward desired state. Kubernetes is built from [the same idea](https://kubernetes.io/docs/concepts/architecture/controller/).

One condition makes it work: **each step must be safe to try twice.** "Make sure the disk exists" is safe. "Add a disk" is not.

## How the converger and reconciler divide the work

### Two truths, two loops

- **The database is the truth for what should exist.** Each machine row has a `state` and a `desired_state`.
- **The runtime is the truth for what does exist.** hostbox asks Docker or Firecracker, and never trusts its own memory of it.

Two loops compare them, for two different reasons:

| | The converger | The reconciler |
|---|---|---|
| Job | Finish what someone asked for | Notice what nobody asked for |
| Runs | At once, when there is an operation | Every 15 seconds |
| Looks at | One machine | The whole host |
| Example | Start this machine | This "running" machine has no container |
| Code | [`Converger._drive`](https://github.com/hwennnn/hostbox/blob/main/hostbox/engine/converger.py) | [`Reconciler.tick`](https://github.com/hwennnn/hostbox/blob/main/hostbox/engine/reconciler.py) |

### The converger: look, choose, do, write

```mermaid
flowchart TD
    A[read the machine and its operation] --> B[ask the runtime what exists]
    B --> C{next_step:<br/>what is the gap?}
    C -->|none| Z[done]
    C -->|one step| D[do it, or commit it]
    D -->|worked| A
    D -->|failed| E[wait 1, 2, 4 ... 30 s] --> A
```

The choice is [`next_step`](https://github.com/hwennnn/hostbox/blob/main/hostbox/domain/lifecycle.py), a pure function. Its heart, `_decide`, reads almost like this chapter's idea. For a machine that is starting:

- The instance is ready? Record that it is `running`.
- A slot is reserved, but there is no ready instance? Launch it.
- No slot? Ask for one.

It holds no step counter. Which step comes next is worked out from what exists, so a new process, with an empty memory, reaches the same answer as the one that died.

It does not try for ever. After 120 seconds of failures, a start gives up and becomes a stop, and the machine says why in `lastError`.

### Write the name down first

One order matters more than the rest. Before hostbox starts an instance, it commits a slot row that already holds **the name the instance will have**. After it destroys one, it deletes the slot last.

```mermaid
sequenceDiagram
    participant C as converger
    participant DB as SQLite
    participant R as runtime
    C->>DB: slot for "demo": instance i_1753
    Note over C,R: a crash here leaves a slot and no instance.<br/>The next look launches i_1753
    C->>R: launch i_1753
    Note over C,R: a crash here leaves an instance the database can name.<br/>The next look finds it ready
    C->>DB: "demo" is running
```

Do it the other way round, and a crash leaves an instance that nothing in the database names, using memory nobody counted. So hostbox can use a blunt rule: **an instance no slot names, and no operation is working on, is an orphan, and is destroyed.**

Disks get the opposite rule. A disk that hostbox does not know is reported and **never deleted** by a loop, because an instance can be made again and your data cannot. Only you remove one, with `hostbox admin gc`.

### The queue is the same trick

When every slot is taken, the operation gets the phase `waiting_for_slot` and its task ends. No thread waits, and no list lives in memory. When a slot is freed, [`admit`](https://github.com/hwennnn/hostbox/blob/main/hostbox/domain/admission.py) reads the waiting rows and grants in order: interactive before batch, then oldest first.

If the first in line does not fit, nobody behind it jumps ahead. That wastes a little room, and means that a big machine is never starved by small ones.

### Leases: what if hostboxd never comes back?

The loops only help while `hostboxd` runs. If it dies for good, its guests would run on, unwatched.

So each guest holds a **lease**: a file, `/run/hostbox/lease`, that `hostboxd` touches on every tick. The guest's first process, [`hostbox-init`](https://github.com/hwennnn/hostbox/blob/main/templates/base/hostbox-init), checks the file's age every 5 seconds, and exits when it is over 300 seconds old. Then the instance ends, and the disk stays.

It is a dead man's switch: not "stop when told", but "stop unless told not to". The spec also has an *activity* lease, which a client holds to say "I am still working, do not idle this machine". Same word, other direction ([operations](/hostbox/spec/ops/)).

## Try it

### Kill hostboxd while a machine waits

Use a fresh Bash with the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it). The pretend host has 4 slots, so ask for 5 machines. Save the second operation's `machineId` for cleanup. Stop if any create fails.

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ hostbox-lab create --host . --name a --no-wait
create op_01magyn80vzcs85c8v5mb83yq4 queued
$ b_id=$(reply=$(hostbox-lab create --name b --no-wait --host . --json) && printf '%s' "$reply" | jq -er '.machineId | select(startswith("m_"))')
$ for m in c d e; do hostbox-lab create --host . --name "$m" --no-wait || break; done
create op_01magyn876tn1f80f3n2v4k1dm queued
create op_01magyn8a4j8hz8ydya8w2qq9d queued
create op_01magyn8d5f2s09h9xz4c4gchc queued
$ hostbox-lab pool
4 of 4 slots, 2048 of 2304 MiB, 4 of 4 vCPUs, 1 queued
machines: 4 running, 1 starting, 0 stopped, 0 suspended, 0 error
invariant violations: 0
```

Now kill the daemon with no warning, and look at what it left behind:

```console
$ lab-crash && sqlite3 "$LAB_DIR/hostbox.sqlite3" "select m.name, m.state, m.desired_state, o.phase from machines m join operations o on o.machine_id = m.id where o.state = 'queued'"
e|starting|running|waiting_for_slot
```

There it is: actual state, desired state, and why they differ. Start a new daemon and free a slot. Nobody asks for `e` again:

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ test -n "${b_id:-}" && hostbox-lab rm --host . "$b_id" --yes
b deleted
$ hostbox-lab ls
NAME  STATE    TEMPLATE   VCPUS  MEM MIB  DISK GIB  ID
e     running  base@fake  1      512      5         m_01magyn8d5q6q51ebn13d9gqfx
d     running  base@fake  1      512      5         m_01magyn8a4qpndmcvqwex9509p
c     running  base@fake  1      512      5         m_01magyn876mwjzz55j4bm0fpvy
a     running  base@fake  1      512      5         m_01magyn80vwq2361vct7at97fe
```

Run `lab-finish` and exit this Bash before moving to the Linux VM.

### Pull a container out from under it

In a fresh [Docker lab](/hostbox/how-to/make-a-lab/) with `jq` installed, use `sg docker 'exec bash'` to enter a Bash with Docker access. Stay there. Switch the lab daemon from detached to a child of this shell so you can crash it later. Stop on any failure. Check that the local lab still has your running `demo` before creating `crash`.

```bash
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT || exit 1
cd ~/hostbox && export PATH="$PWD/.venv/bin:$PATH" || exit 1
test -x /usr/local/bin/hostbox-lab && hostbox-lab down --keep || exit 1
hostbox-lab up --runtime docker &
docker_pid=$!
```

Wait for the startup message, then run `hostbox-lab ls --host .` and `hostbox-lab create --host . --name crash`. You need two running machines. The second one matters: if every machine is gone at once, hostbox takes it for a restart of the whole host, and says that instead. Remove `demo`'s container, and hostbox believes the old story for a few seconds:

```console
$ id=$(hostbox-lab get --host . demo --json | jq -er '.id | select(startswith("m_"))')
$ sudo docker rm -f "hostbox-${id:?check demo first}"
hostbox-m_01magyjbhzhgacpebj1v26bpt2
$ hostbox-lab ls --host .
NAME   STATE    TEMPLATE           VCPUS  MEM MIB  DISK GIB  ID
crash  running  base@a5b419672f5a  1      512      5         m_01magyka2v29rwk34v6yqh8bqc
demo   running  base@a5b419672f5a  1      512      5         m_01magyjbhzhgacpebj1v26bpt2
```

The reconciler ticks every 15 seconds. Here it took six:

```console
$ hostbox-lab ls --host .
NAME   STATE    TEMPLATE           VCPUS  MEM MIB  DISK GIB  ID
crash  running  base@a5b419672f5a  1      512      5         m_01magyka2v29rwk34v6yqh8bqc
demo   stopped  base@a5b419672f5a  1      512      5         m_01magyjbhzhgacpebj1v26bpt2
$ hostbox-lab get --host . demo | tail -1
last error:      2026-12-23 07:59:50 UTC: The machine stopped on its own while the host kept running. Its disk was kept; whatever was running in it was lost. (instance_lost)
```

It did not quietly start the machine again. The work in it was lost, and hiding that would be a lie. (`hostbox set demo --start-on-boot` asks for a restart after the whole host reboots, and only then.)

### Let the switch fire

Start `demo` again, so that two are running, and leave a file on its disk. Then kill `hostboxd` in the lab, and this time do not bring it back. Check that the job still holds the daemon lock. The containers do not care, at first:

```console
$ hostbox-lab start --host . demo
demo running
$ hostbox-lab exec --host . demo -- 'touch /data/home/x'
$ jobs -pr | grep -Fxq "$docker_pid" && .venv/bin/python -c 'from pathlib import Path; from hostbox.lock import holder; import sys; sys.exit(holder(Path.home()/".hostbox/hostboxd.pid") != int(sys.argv[1]))' "$docker_pid" && kill -KILL "$docker_pid" || exit 1
$ wait "$docker_pid" || test "$?" = 137 || exit 1
$ date +%T
15:59:51
$ sudo docker ps --format '{{.Names}} {{.Status}}'
hostbox-m_01magyjbhzhgacpebj1v26bpt2 Up Less than a second
hostbox-m_01magyka2v29rwk34v6yqh8bqc Up 15 seconds
hostbox-keep-1199f838-d80a-4a04-92e6-1ddd98af543e-a8550971 Up 16 seconds
```

Count them every 10 seconds, with nothing else running. It takes 5 minutes, and stops by itself at 0. The last two lines:

```console
$ while n=$(sudo docker ps -q --filter name=hostbox-m_ | wc -l); echo "$(date +%T) $n machines up"; [ $n != 0 ]; do sleep 10; done
16:04:52 2 machines up
16:05:02 0 machines up
```

Both guests ended themselves. Bring `hostboxd` back, and it finds two machines that say `running` and two dead instances. It repairs the rows, and the files are still there:

```console
$ hostbox-lab up --runtime docker --detach
hostboxd running on http://127.0.0.1:8817
$ hostbox-lab get --host . demo | tail -1
last error:      2026-12-23 08:05:04 UTC: Every running machine on this host stopped at once, as when the host restarts. Its disk was kept; whatever was running in it was lost. (instance_lost)
$ hostbox-lab start --host . demo
demo running
$ hostbox-lab exec --host . demo -- 'ls /data/home'
x
```

## Failed checks and stale state after a reboot

**A guard that removed the innocent.** Machines with an allowlist need a small proxy container. While looking at the host, hostbox checked that each of them was cut off from Docker's own name server, and removed any guest that was not. That is a sound rule.

But the check first built the proxy's image if it was missing. With no network, the build failed, the check failed with it, and "the check failed" was treated like "the guest is unsafe". One failed build would have deleted **every running allowlist machine**. A rehearsal of an upgrade found it.

| Before | Now |
|---|---|
| A failed look counts as a bad answer | A look builds nothing, and a failed one proves nothing |
| All guests removed | Guests left alone, and the error shown |

In a loop that destroys things, **"I could not look" and "I looked, and it is wrong" must be different values.** You can see the same care in `tick`, which reads the database before and after it lists the host, and repairs only a machine that did not change in between.

**Too early to answer.** After a reboot, the database said `running` for machines that had died with the host. A start answered "already running", and the next command failed. Now requests wait for the first full look.

## What a restart policy can recover

**Why not `docker run --restart=always`?** Docker would restart a container after a crash, and knows nothing of slots, idle stops, or that you asked for a stop while it was down. Two systems would then hold a desired state, and they would fight.

**Why not Kubernetes?** It is this idea, built for many hosts. hostbox has one host and one owner. The whole of its store is a SQLite file, and you can read the whole loop in an afternoon.

**Why trust it?** Not because it looks right. The order of the steps is also written as a small model, and a checker visited every reachable state, crashes included. Turn off "write the name down first" in the model, and it finds a broken state in 4 steps. [The lifecycle model](/hostbox/spec/lifecycle/) has the results, and [the crash tests](https://github.com/hwennnn/hostbox/blob/main/tests/engine/test_crash_matrix.py) do the same to the real code.

**What it costs.** A surprise takes up to 15 seconds to notice, and every step has to look before it acts.

## Check yourself

1. hostboxd dies just after it launches a container and before it writes "running". What does the next hostboxd do with that container?
2. The reconciler finds a container and a disk that the database does not know. What happens to each, and why not the same thing?
3. You stop `hostboxd` with `kill -9` and go to lunch. What is still running when you are back an hour later?

<details>
<summary>Answers</summary>

1. It keeps it. The slot row already names that instance, so the converger finds it ready and commits `running`.
2. The container is destroyed, and the disk is only reported. A container can be made again. Data cannot.
3. No machines. Their leases ran out after about 5 minutes. Their disks are all there.

</details>

**Next:** [4. What a microVM is](/hostbox/guide/04-what-a-microvm-is/): the same machine, with a kernel of its own.
