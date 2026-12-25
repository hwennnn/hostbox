# CLI reference

Use `hostbox --help` for the command list. Add `--help` at the level you need. For example, `hostbox jobs --help` lists job actions and `hostbox create --help` lists the settings for a new machine. All three work without a running host.

## Choose a command

Read each name below after `hostbox`. For a first session, follow [Setup](/hostbox/setup/). For commands that change an installed host, see [Run a host](/hostbox/how-to/run-a-host/).

| Goal | Commands |
|---|---|
| Start or stop a development daemon | `up`, `down` (stops every machine first) |
| Manage a Linux install or inspect the host | `host`, `doctor`, `status` |
| Connect a client or open the dashboard | `connect`, `pair`, `hosts`, `open` |
| Inspect usage or manage the queue | `pool`, `audit`, `admin` |
| Prepare an image | `template` |
| Run one command in a disposable machine | `run` |
| Keep a machine for more work | `create`, `ls`, `get`, `set`, `exec`, `jobs` |
| Keep the disk and end the processes | `stop`, then `start` |
| Save memory and free a slot on Firecracker | `suspend`, then `resume` |
| Copy a disk | `snapshot`, `fork` |
| Inspect a machine | `metrics`, `logs`, `egress` |
| Read or transfer files | `files`, `push`, `pull` |
| Reach a service or screen | `port`, `desktop` |
| Delete a machine and its disk permanently | `rm` |
| Manage agent access and proxy credentials | `token`, `secrets` |
| Serve tools over stdio | `mcp` |
| Measure performance | `bench` |

## Working with a machine

Replace `NAME` with the [saved host name](/hostbox/machines/#choose-a-host) and `ID` with the machine ID from `hostbox ls --host NAME`. An exec can start a stopped machine. The examples below assume you have a running workspace.

### Files

To bring a result back to your computer, check the remote path first. Choose a new local filename so you don’t overwrite an earlier result.

```sh
hostbox files --host NAME ID /data/home
```

For example, after [saving a note](/hostbox/machines/#keep-a-workspace), copy it into the current directory.

```sh
hostbox pull --host NAME ID /data/home/note ./note.txt
```

To send a file in the other direction, put the local path first, as in `hostbox push --host NAME ID ./note.txt /data/home/copy.txt`.

### Background jobs

Use a job when you expect to close the terminal before a command finishes. To print the note from the previous example in a job, run the following command.

```sh
hostbox jobs start --host NAME ID -- cat /data/home/note
```

Use `hostbox jobs ls --host NAME ID` to find its ID. Replace `JOB` with that ID.

```sh
hostbox jobs wait --host NAME ID JOB
hostbox jobs logs --host NAME ID JOB
```

The log should contain `saved`. Disconnecting the client leaves a job running, but the job alone won’t prevent idle shutdown. `jobs wait` and `jobs logs -f` keep the machine active while connected. For unattended work, `--idle none` disables the idle timeout. The maximum runtime still applies.

Stopping the machine ends its processes. A job with no recorded exit status may then appear as `lost`. See [job states and storage](/hostbox/spec/api/#jobs).

### Inspect a slow machine

| Question | Command |
|---|---|
| Is the machine still starting? | `hostbox get --host NAME ID` |
| How full is the pool, and how many requests are queued? | `hostbox pool --host NAME` |
| Which operations ran recently? | `hostbox logs --host NAME ID` |
| How much CPU and memory did it use? | `hostbox metrics --host NAME ID --since 1h` |
| Which requests reached the outbound proxy? | `hostbox egress --host NAME ID` |

For a specific process, use its job log. The machine log records operations.

## Before scripting

Check which [host and token](/hostbox/reference/configuration/#client) the command will use. Put the guest command after `--` so its flags reach the guest. For instance, `hostbox exec --help` shows where the machine name goes. Use `jobs` for work that must outlive the connection.

The [CLI contract](/hostbox/spec/api/#cli) defines output, [exit codes](/hostbox/spec/api/#exit-codes) and which operations wait.
