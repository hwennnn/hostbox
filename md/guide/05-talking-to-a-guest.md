# 5. Talking to a guest

A command in a microVM prints `hello` to standard output, writes `oops` to standard error and exits with code 3. The microVM has no network card. How does `hostbox exec` get all three results back?

The first process inside the guest starts the command and sends the results over a socket called a *vsock*. You'll read the messages on that socket yourself and see why Docker can start the same command without a program listening inside the container.

**Allow about 12 minutes.** You'll need [chapter 4](/hostbox/guide/04-what-a-microvm-is/) and the same Firecracker lab. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Who starts the process inside the guest?

On Docker, "run `ls` in that machine" is easy to say. The guest is a set of processes on your kernel, so your kernel can start one more and place it in the same namespaces.

A microVM has nothing to join. From the host it is one process, `firecracker`, with a block of memory. The guest's processes are numbers in tables inside that memory, and only the guest's kernel knows how to add one.

So somebody inside must do it for you. That gives four new questions:

| Question | Why it is not obvious |
|---|---|
| How do you reach somebody inside? | Most machines have no network at all |
| Who may ask? | A guest process must not be able to pose as the host |
| How do two output streams and an exit code share one connection? | A connection is only bytes, in order |
| When is a command over? | It may leave children behind that still write |

## Vsock and the command protocol

**Vsock: a socket with no network.** [Vsock](https://man7.org/linux/man-pages/man7/vsock.7.html) is a socket family made for this. An address is a number for the machine, its **CID**, and a port. The host is always CID 2. There are no IP addresses, no routes, and no network card, so a machine with no network can still be reached.

**Firecracker's end is a file.** On the guest's side it is a real vsock. On the host's side Firecracker [shows it as a Unix socket](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/docs/vsock.md), `v.sock`. You connect, write `CONNECT 52`, read `OK`, and from then on the bytes come out of port 52 in the guest. No host kernel module takes part.

**Frames: many things on one connection.** Each message is one byte for its kind, four bytes for its length, and then the bytes. That is the whole trick behind keeping stdout, stderr, and the exit code apart:

```text
 kind   length        payload
+----+-------------+--------------------+
| 16 | 0 0 0 6     | h e l l o \n       |     16 = stdout
+----+-------------+--------------------+
| 18 | 0 0 0 3     | code signal flags  |     18 = the exit, always last
+----+-------------+--------------------+
```

**Process 1 has a second job.** The first process in any Linux system is special. The kernel starts this one, and it starts everything else. It must mount `/proc` and the rest, and it must collect every orphan that dies, or they pile up as zombies. If it exits, the kernel panics. In a normal system that is systemd. In a microVM that only ever runs commands for somebody else, one small program can be both.

## Try it: be hostboxd for a minute

You can speak this protocol yourself. In the lab, as root, with a machine named `demo` running, run `work=$(mktemp -d) && cd "$work"` first. Stop if that fails. Save this as `talk.py` there and use the same directory for `note`:

```python
import json, socket, struct, sys

s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
wire = s.makefile("rwb")

wire.write(b"CONNECT 52\n")
wire.flush()
print("firecracker says", wire.readline())

ask = json.dumps({"argv": ["bash", "-c", "echo hello; echo oops >&2; exit 3"],
                  "cwd": "/", "user": "agent", "timeout_seconds": 5}).encode()
wire.write(struct.pack(">BI", 1, len(ask)) + ask)     # 1 = run this
wire.write(struct.pack(">BI", 2, 0))                  # 2 = stdin, empty: no more
wire.flush()

kind = None
while kind != 18:                                     # 18 = the exit
    kind, length = struct.unpack(">BI", wire.read(5))
    print("kind", kind, "length", length, wire.read(length))
```

```console
# python3 talk.py /var/lib/hostbox/jail/firecracker/*/root/v.sock
firecracker says b'OK 1073741871\n'
kind 16 length 6 b'hello\n'
kind 17 length 5 b'oops\n'
kind 18 length 3 b'\x03\x00\x00'
```

No Docker, no network, no `hostbox` command: you ran a program inside another computer through one socket file. (The number after `OK` is only the host's port for this connection.) The last frame is three numbers: exit code 3, no signal, no flags. (With two machines running, name one jail in place of the `*`.)

**Now try from the inside.** Could a guest process open port 52 and ask to run something as another user?

```console
# hostbox-lab exec demo -- 'python3 - <<P
import socket
for cid in (3, 1, 2):
    s = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM); s.settimeout(3)
    try: s.connect((cid, 52)); print(cid, "connected")
    except OSError as e: print(cid, e)
P'
```

It answers one line for each:

```text
3 [Errno 19] No such device
1 [Errno 110] Connection timed out
2 [Errno 104] Connection reset by peer
```

| Asked for | Got | Because |
|---|---|---|
| 3, the guest itself | No such device | Its kernel is built without vsock loopback |
| 1, "local" | A timeout | It goes out to Firecracker, which drops it |
| 2, the host | A reset | It reaches the host's side, where nobody listens |

None leads to the agent. And the agent hangs up on any caller that is not CID 2 ([`mayConnect`](https://github.com/hwennnn/hostbox/blob/main/agent/main.go)). Two locks, because this door leads to every user in the machine.

## Exit codes, process groups and output limits

```mermaid
sequenceDiagram
    participant C as hostbox exec
    participant H as hostboxd
    participant F as Firecracker (v.sock)
    participant A as hostbox-agent, in the guest
    participant P as the command

    C->>H: POST .../exec
    H->>F: CONNECT 52
    F->>A: a vsock connection
    H->>A: EXEC {argv, cwd, env, user, timeout}
    A->>P: start, as user agent, in a process group of its own
    P-->>A: bytes on two pipes
    A-->>H: STDOUT, STDERR, STDOUT ...
    P-->>A: it ends
    A-->>H: EXIT 3
    H-->>C: exit code 3
```

- **One connection for each command.** Nothing has to be sorted out between two commands. To end one, the host sends a `KILL` frame on its own connection.
- **The agent is two processes.** Process 1 ([`becomeInit`](https://github.com/hwennnn/hostbox/blob/main/agent/guest_linux.go)) mounts, opens port 52, and collects orphans. A child of it serves the port. If the child dies, process 1 starts another on the same socket.
- **The host's side** is one file: [`agent_client.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/agent_client.py).

**Exit codes follow the shell's rules,** so a script sees what it would see at home:

| The command | Exit code | Try |
|---|---|---|
| Ended by itself | Its own | `hostbox-lab exec demo -- 'exit 3'` gives 3 |
| Was killed by signal N | 128 + N | `hostbox-lab exec demo -- 'kill -9 $$'` gives 137 |
| Took too long | 124 | `hostbox-lab exec demo --timeout 2 -- 'sleep 60'` gives 124 |
| Was not found | 127 | `hostbox-lab exec demo -- nosuch` gives 127 |

**Killing a command kills its children too.** Each command gets [a process group](https://man7.org/linux/man-pages/man2/setpgid.2.html) of its own, and a timeout or a kill ends the whole group. Two things survive on purpose: a child that left the group with `setsid`, and any child of a command that ended by itself.

**Output has a limit.** Ask for 3 MB, and you get 1 MiB and a note. Ask for a stream, and you get all of it, at the speed you read it:

```console
# hostbox-lab exec demo -- 'yes | head -c 3000000' | wc -c
hostbox: output was cut at 1 MiB a stream; --stream gets all of it
1048576
# hostbox-lab exec demo --stream -- 'yes | head -c 3000000' | wc -c
3000000
```

Otherwise one `yes` in a guest could fill hostboxd's memory. The limit protects the *host*, so it lives in the host ([`held_output.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/held_output.py)).

**Files are commands.** There is no file protocol. `hostbox push` runs a small bash script in the guest that writes a temporary file, flushes it, and renames it into place ([`guest_files.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/guest_files.py)). So a file is there or it is not, never half, and it works the same on both runtimes:

```console
# echo "hello from the host" > note && hostbox-lab push demo note
# hostbox-lab exec demo -- 'cat ~/note; ls -l ~/note'
hello from the host
-rw-r--r-- 1 agent agent 20 Dec 23 08:29 /data/home/note
```

## The same thing on Docker

The engine has [an API for this](https://docs.docker.com/reference/api/engine/), and [`docker.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/docker.py) uses it. Look at what comes back over the wire, for the same command in a container:

```console
# api() { curl -s --unix-socket /var/run/docker.sock "$@"; }
# docker run -d --name try busybox sleep 600
# id=$(api http://d/v1.44/containers/try/exec -H 'Content-Type: application/json' -d \
  '{"AttachStdout": true, "AttachStderr": true, "Cmd": ["sh", "-c", "echo hello; echo oops >&2; exit 3"]}' | jq -r .Id)
# api http://d/v1.44/exec/$id/start -H 'Content-Type: application/json' -d '{}' | xxd
00000000: 0100 0000 0000 0006 6865 6c6c 6f0a 0200  ........hello...
00000010: 0000 0000 0005 6f6f 7073 0a              ......oops.
# api http://d/v1.44/exec/$id/json | jq .ExitCode
3
# docker rm -f try
```

It is the same idea. One byte says which stream (1 or 2), four bytes say how long, and then the bytes. Two teams met the same problem and drew the same picture.

| | Firecracker | Docker |
|---|---|---|
| Who starts the process | hostbox's agent, in the guest | The engine, from outside |
| The way in | Vsock, as a Unix socket | The engine's API, on a Unix socket |
| The exit code comes | As the last frame | From a second question |
| Process 1 | `hostbox-agent`: mounts, orphans, the 5-minute lease, commands | `hostbox-init`: orphans, the 5-minute lease |
| hostbox must keep up to date | A program inside every guest | Nothing |

Everything above this line in hostbox, the API, the CLI, the tools, sees one interface with one `exec` ([`base.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/base.py)). [One set of tests](https://github.com/hwennnn/hostbox/blob/main/tests/conformance/test_runtime_contract.py) runs against every runtime, and that is what keeps the two columns telling the same story.

## Missing files and commands that kept running

**A plain bash trick failed, only on Firecracker.** `read a b < <(echo 1 2)` said `/dev/fd/63: No such file or directory`. `/dev/fd` is not made by the kernel. It is a link that a container engine quietly makes in every container. In a microVM nobody had, because the "engine" there is ours.

| Before | Now |
|---|---|
| The same template worked on Docker and broke on Firecracker | Process 1 makes the four links, in [`makeDevLinks`](https://github.com/hwennnn/hostbox/blob/main/agent/main.go) |
| No test compared the two | A contract test does this on every runtime |

**A command was recorded as ended while it still ran.** hostboxd can die with commands running. The next one ends them, and to find them in a microVM, it searched for a secret word in each process's environment. A command started as `env -i ...` has an empty environment. The search found nothing, and "nothing found" was written down as "it has ended". Now the agent remembers which process belongs to which word, and answers only when that process is gone.

**The command that would not end.** `sleep 30 & echo started` finishes at once, but the `sleep` keeps the output pipe open. Wait for the pipe to close, and a command that took 1 ms takes 30 s. The agent waits for the *process*, and then gives the pipes 0.1 s more:

```console
# time hostbox-lab exec demo -- 'sleep 30 & echo started'
started

real	0m0.144s
```

The `sleep` is still running in there, as it would be in your own shell.

The lesson: "not found" and "finished" are different answers, and so are "the process ended" and "the pipe closed".

## Why use vsock instead of SSH or a serial console?

**Why not SSH into the guest?** It needs a network, keys, and a user account, and most machines have no network on purpose. It also puts a large program that parses hostile input on the host's side.

**Why not put the agent's work in the serial console?** One byte at a time, as chapter 4 counted, and one stream for everything.

**Why bash for files, and not three more frame types?** Because then Docker would need them as well. Built on `exec`, there is one version to get right.

**What it costs.** The agent is inside every template's root. A new frame needs a new agent, and a machine that has been running for a week has the old one. So the host asks what an agent can do and has a fallback, and that code can never be deleted lightly.

## Check yourself

1. A machine has no network at all. How does `hostbox exec` reach it?
2. Why does the exit frame have to be last, and what gets harder if stdout and stderr have a connection each?
3. The agent child process crashes while three commands run. Does the machine die?

<details>
<summary>Answers</summary>

1. Through vsock. It is a device, like the disk, and not a network card. The host's end is a Unix socket in the machine's jail.
2. After it, the reader knows that nothing more will come, and can stop. With two connections, "is it over?" needs an answer from both, and one may stay open after the other says yes.
3. No. Process 1 is a different process, and a second later it starts a new child on the same port. The three connections are lost, and the host records those commands as killed, 137.

</details>

**Next:** [6. Disks that share](/hostbox/guide/06-disks-that-share/): where the machine's files are, and why a 5 GiB disk can take 3 MB.
