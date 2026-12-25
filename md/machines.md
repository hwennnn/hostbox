# Run commands and keep files

Use `run` for a single command. Use `create` when a second command needs the files the first one wrote.

## Choose a host

These examples use a [verified installation](/hostbox/setup/#check-the-source) with a base template and a free slot. If you don't have one, [try the local simulator](/hostbox/quickstart/).

```sh
hostbox hosts ls
```

Replace `NAME` below with the saved name of your [paired host](/hostbox/setup/#4-connect-the-agents-computer). Check its address. The star marks the default. An explicit name selects that entry, but an inherited `HOSTBOX_TOKEN` can override its credential. Check [client settings](/hostbox/reference/configuration/#client) before proceeding.

```sh
hostbox ls --host NAME
```

If the host is unreachable or you don't recognize the machines, [check the connection](/hostbox/how-to/troubleshoot/) before creating anything.

## Run once

```sh
hostbox run --host NAME -- uname -a
```

The output identifies the Linux kernel the guest sees. Hostbox then deletes the temporary machine and its disk. Copy any output you need from stdout. Use a persistent machine if you need to retrieve files later.

## Keep a workspace

Create a machine and record its ID. This example needs `jq`. If the name is taken or creation fails, stop. An existing machine with the same name could belong to someone else.

```sh
command -v jq >/dev/null &&
workspace=$(reply=$(hostbox create --host NAME --name notes --json) &&
  printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))') &&
printf '%s\n' "$workspace"
```

Continue in this shell only if you received a new ID starting with `m_`. Write a note to the machine's disk. The quotes keep the redirection inside the guest.

```sh
hostbox exec --host NAME "${workspace:?}" -- 'echo saved > /data/home/note' &&
hostbox stop --host NAME "${workspace:?}"
```

Stopping releases the slot and ends running processes. The disk still counts against the host's storage budget. Start the same machine again and read the note.

```sh
hostbox start --host NAME "${workspace:?}" &&
hostbox exec --host NAME "${workspace:?}" -- cat /data/home/note
```

You should see `saved`. A file in `/tmp` would have disappeared. A command that needs a running instance can also start a stopped machine automatically.

## Delete the workspace

Deletion removes the disk, including the note. Check the host and the ID against the create response. To keep the machine for later, use `stop` instead.

```sh
hostbox rm --host NAME "${workspace:?}"
```

Check the ID in the prompt and type `y` to confirm. Repeat `hostbox ls --host NAME`. The deleted ID should be gone.

## Related commands

| Task | Commands |
|---|---|
| Run a process after the client disconnects | `hostbox jobs` |
| Transfer files | `hostbox push`, `hostbox pull` |
| Copy a stopped machine or save a disk version | `hostbox fork`, `hostbox snapshot` |
| Save a running instance's memory on Firecracker | `hostbox suspend`, `hostbox resume` |
| Reach a guest service or desktop | `hostbox port`, `hostbox desktop` |

See the [CLI reference](/hostbox/reference/cli/), [runtime limits](/hostbox/reference/limits/) and [client examples](/hostbox/clients/).
