# 1. One machine's life

Write `kept` to `/data/home/note` and `gone` to `/tmp/note`. Stop the machine, start it again and read both files. The first still says `kept`. The second is missing.

What exactly restarted? The machine has the same ID and disk, but the process reading the file runs in a new container or microVM. You can see the change in Hostbox's database. Look for a different `instance_id` on the second start.

The [exercise](/hostbox/guide/01-one-machines-life/#try-it) takes about 12 minutes. It uses the local simulator and a [verified checkout](/hostbox/setup/#check-the-source). You can also follow the transcript. [Glossary](/hostbox/guide/glossary/)

## What survives a stop?

| Word | What it is | How long it lives |
|---|---|---|
| **Machine** | A name, settings, and a disk | Until you delete it |
| **Instance** | One run of the machine: a container or a microVM | Until it stops. The next start makes a new one |
| **Slot** | The CPU and memory one instance may use | As long as its instance |
| **Operation** | One change you asked for, such as a start | Until it succeeds or fails |

A host with four slots can store 40 machines if it has enough disk space. Only four can run at once. Stopping one frees its slot for another machine.

Hostbox mounts the machine's disk at `/data` and puts the home directory at `/data/home`. The next instance mounts the same disk and starts with a fresh `/tmp`. Deleting the machine removes the disk too.

## From the CLI to the runtime

```mermaid
flowchart LR
    CLI[hostbox CLI] --> API
    MCP[an agent, over MCP] --> API
    subgraph D[hostboxd]
        API[API] -->|records the request| DB[(SQLite)]
        CONV[converger] <-->|reads state,<br/>records progress| DB
    end
    CONV --> RT[runtime:<br/>docker, firecracker, or fake]
    RT --> I[the instance]
    RT --> K[the disk]
```

When you run `hostbox create`, the **API** checks your request and records it in SQLite. It can return an operation ID before there’s a disk to mount.

The **converger** reads that record and checks what exists on the host. It asks the [runtime](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/base.py) to create the disk and launch an instance, recording progress after each step. Docker and Firecracker implement those steps differently. The simulator lets us inspect the same database changes without booting a guest.

### Creating a machine

```mermaid
sequenceDiagram
    participant You as hostbox create
    participant API
    participant DB as SQLite
    participant C as converger
    participant R as runtime
    You->>API: POST /v1/machines
    API->>DB: one commit: a machine "creating", an operation "queued"
    API-->>You: 202, here is the operation
    API->>C: look at this machine
    C->>R: make the disk
    C->>DB: the machine is "starting"
    C->>DB: reserve a slot, and name the instance
    C->>R: launch the instance with that name
    C->>DB: the machine is "running", the operation succeeded
    You->>API: is the operation done?
    API-->>You: yes
```

Four functions handle the request.

1. **[`create_machine`](https://github.com/hwennnn/hostbox/blob/main/hostbox/api/routes.py)** takes the request. Sizes this host can never hold are refused here.
2. **[`request`](https://github.com/hwennnn/hostbox/blob/main/hostbox/domain/lifecycle.py)** decides whether the change is legal from the machine's state. It is a pure function: rows in, rows out, no I/O.
3. **[`Converger.kick`](https://github.com/hwennnn/hostbox/blob/main/hostbox/engine/converger.py)** wakes one task for this machine, and that task runs `_drive` until nothing is left to do.
4. **[`next_step`](https://github.com/hwennnn/hostbox/blob/main/hostbox/domain/lifecycle.py)** looks at the row and at the world, and names the next step. [Chapter 3](/hostbox/guide/03-desired-and-actual/) is about this loop.

The CLI waits for the operation to finish after the API returns `202`. Notice that Hostbox reserves the slot and records the instance ID **before** launch. If the daemon crashes during launch, it knows which instance to look for when it restarts.

### Machine states

A machine is always in one of 11 states. These are the ones you will see most:

```mermaid
stateDiagram-v2
    [*] --> creating
    creating --> starting: disk made
    starting --> running: instance ready
    running --> stopping: stop, idle, or its time is up
    stopping --> stopped: instance gone
    stopped --> starting: start
    stopped --> deleting: delete
    running --> deleting: delete
    deleting --> [*]: disk removed
```

`starting` means work is still in progress. `running` means the instance passed its ready check and you can use it. The diagram leaves out five states. Firecracker can save and restore memory through `suspending`, `suspended` and `resuming`. A disk problem can put a machine in `error`. After deletion, a `deleted` row stays for seven days so a retry can get the same answer. [Domain](/hostbox/spec/domain/) has the full table.

**Stops you did not ask for.** By default a machine stops after 30 minutes idle, and after 8 hours of running. A loop called the [reaper](https://github.com/hwennnn/hostbox/blob/main/hostbox/engine/reaper.py) checks every 15 seconds. It has no shortcut: it submits a stop operation, as you would.

## Try it

You need Bash, Git, uv, Python 3.13 (uv can install it), `jq` and `sqlite3`. The simulator implements the few shell commands used here. Docker can stay off.

For each chapter that uses the simulator, open a fresh Bash at the checkout root. Enter the reviewed ID again and repeat the final [source check](/hostbox/setup/#check-the-source). If it matches, run the block below and keep using that shell.

```bash
git ls-files --error-unmatch docs/guide/lab.bash >/dev/null &&
test -r docs/guide/lab.bash && unset UV_PROJECT_ENVIRONMENT &&
test ! -L .venv && test ! -L .venv/bin && test ! -L .venv/bin/hostbox &&
uv sync --locked --reinstall-package hostbox &&
test -x .venv/bin/python && test -x .venv/bin/hostbox &&
test ! -L .venv/bin/hostbox && source docs/guide/lab.bash
```

If the helper is missing or setup fails, stop and leave this shell. Never substitute plain `hostbox` for a lab command, even for shutdown or cleanup. The helper prints a new private directory (`$LAB_DIR`). `lab-start` runs the fake daemon as a child of this shell. The OS picks a free port each time and the helper reads `$LAB` from the daemon. Port 8931 in transcripts is an example. Bash job messages are omitted.

Stop on any unexpected error. `lab-crash` checks the shell job and daemon lock before killing that child. `lab-finish` stops it normally and waits before deleting the private directory. If shutdown fails, keep the files and inspect `$LAB_DIR/log`. After a successful finish, exit this Bash.

### Which hostbox will a command reach?

You may already have a real hostbox. The exercises never use its command:

| You type | It reaches |
|---|---|
| `hostbox-lab` | The fake daemon in this shell. Inside the Linux lab VM the same name runs the VM’s CLI |
| `hostbox` | The host selected by your command or environment, otherwise the default marked `*` by `hostbox hosts ls` |

**Don't shorten `hostbox-lab` to `hostbox`.** On a Mac, a plain `hostbox down` can stop the whole virtual machine. If `HOSTBOX_URL` selects another address and no named host takes precedence, the CLI refuses to stop the VM. If that URL matches a running developer daemon on the Mac, the CLI can stop that daemon instead. To check first, ask `hostbox-lab status`, once the lab is up.

**Create a machine and inspect its slot.** Save the ID from the create response for cleanup. The dot bypasses saved hosts and the wrapper supplies the lab URL. Stop on any failed create, even if the name already exists. Note the instance ID in the last line.

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ hostbox-lab status | grep -E "hostboxd|runtime"
hostboxd:   up at http://127.0.0.1:8931, version 0.1.0
runtime:    fake
isolation:  none. The fake runtime runs no guest.
$ demo_id=$(reply=$(hostbox-lab create --name demo --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))') && echo "$demo_id"
m_…
$ sqlite3 "$LAB_DIR/hostbox.sqlite3" "select instance_id, vcpus, mem_mib from slots"
i_826cc6ce887447509f4a51d3fd|1|512
```

**Write the files and stop the machine.** Check the pool for zero occupied slots and one stopped machine.

```console
$ hostbox-lab exec demo -- 'echo kept > /data/home/note'
$ hostbox-lab exec demo -- 'echo gone > /tmp/note'
$ hostbox-lab stop demo
demo stopped
$ hostbox-lab ls
NAME  STATE    TEMPLATE   VCPUS  MEM MIB  DISK GIB  ID
demo  stopped  base@fake  1      512      5         m_01magynnc0nq5wspkz4wb15bkb
$ hostbox-lab pool
0 of 4 slots, 0 of 2304 MiB, 0 of 4 vCPUs, 0 queued
machines: 0 running, 0 starting, 1 stopped, 0 suspended, 0 error
invariant violations: 0
```

**Start the machine again.** Compare the instance ID with the one you saved above.

```console
$ hostbox-lab start demo
demo running
$ sqlite3 "$LAB_DIR/hostbox.sqlite3" "select instance_id, vcpus, mem_mib from slots"
i_7f38bee59a1a491abb0a70449f|1|512
$ hostbox-lab exec demo -- cat /data/home/note
kept
$ hostbox-lab exec demo -- cat /tmp/note
No such file or directory
```

The last command is supposed to fail. The missing file tells you that the new instance has a fresh `/tmp`. Continue if the first file printed `kept` and only the second was missing.

**Read the event log.** Look for two `slot_granted` events, one for each start.

```console
$ sqlite3 "$LAB_DIR/hostbox.sqlite3" "select substr(at,12,12), kind, data from events order by seq"
08:00:51.583|machine_state|{"state":"creating"}
08:00:51.587|machine_state|{"state":"starting"}
08:00:51.589|slot_wanted|{}
08:00:51.590|slot_granted|{"waitMs": 6}
08:00:51.592|machine_state|{"state":"running"}
08:00:51.864|machine_state|{"state":"stopping"}
08:00:51.867|machine_state|{"state":"stopped"}
08:00:52.077|machine_state|{"state":"starting"}
08:00:52.078|slot_wanted|{}
08:00:52.080|slot_granted|{"waitMs": 3}
08:00:52.083|machine_state|{"state":"running"}
```

**Delete the machine and close the lab.**

```console
$ test -n "${demo_id:-}" && hostbox-lab rm --host . "$demo_id" --yes
demo deleted
$ lab-finish
hostboxd stopped.
```

## Why a stopped machine needs a volume reference

When Hostbox stops a Docker machine, it removes the container. That leaves the disk in an awkward position. Hostbox still has a row for it, but Docker sees a volume with no container attached. A scheduled `docker volume prune -a` can delete it.

For volumes at risk, Hostbox keeps a small container named `hostbox-keep-...` that references the volumes even while the machine is stopped. Docker then considers them in use. [Disk pool installations](/hostbox/spec/runtime/#what-holds-a-volume) use a different volume type and don’t need the extra container.

## What if the daemon crashes?

Suppose the runtime creates a disk and the daemon crashes before it launches the container. If you only looked at Docker, you’d see a volume and no running machine. That’s also what you might see after a normal stop.

The database distinguishes those cases. A stopped machine can stay stopped. An unfinished create still needs an instance. [Chapter 3](/hostbox/guide/03-desired-and-actual/) follows the code that compares the record with the host and decides what to do next.

## Check yourself

1. A machine is stopped. Which of these still exist: its disk, its slot, its instance, its row?
2. An agent saves its work in `/tmp/result.txt`, and the machine goes idle for an hour. What happens to the file?
3. `hostbox create` prints `demo running`. Which part of hostbox started the instance, and which part answered your first request?

<details>
<summary>Answers</summary>

1. The disk and the row. The slot goes when the instance does.
2. It is lost. The machine stops after 30 minutes, and `/tmp` belongs to the instance. In `/data/home` it would be safe.
3. The converger started it, through the runtime. The API answered `202` before that, and the CLI then waited on the operation.

</details>

Next, [build a container by hand](/hostbox/guide/02-what-a-container-is/).
