# Glossary

The chapter links point to examples of each term in the [systems tutorial](/hostbox/tutorial/).

## A to D

| Word | What it means | Chapter |
|---|---|---|
| **Agent** | A program steered by an AI model that uses a computer. It is not the same as `hostbox-agent`, below. | [1](/hostbox/guide/01-one-machines-life/) |
| **Allowlist** | A list of the only hosts a machine may reach. Everything else is refused. | [8](/hostbox/guide/08-one-way-out/) |
| **Availability zone** | One or more separate buildings in a region of a cloud. Copies in two zones survive a fire in one. | [20](/hostbox/guide/20-cloud/) |
| **Backpressure** | A slow reader makes the writer wait, instead of a pile growing between them. | [17](/hostbox/guide/17-streaming/) |
| **Balloon** | A driver in a guest that talks to the host about memory. hostbox uses it only so that the guest can report free pages. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **Bearer token** | A secret that works for whoever holds it, like a door key. | [12](/hostbox/guide/12-the-api/) |
| **Capability** | One piece of root's power, such as "may change the network". A process can hold some and not others. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Cardinality** | How many separate series a metric makes. A label with a user's id makes one for each user. | [19](/hostbox/guide/19-observability/) |
| **Cascading failure** | A small fault that callers' retries keep alive after its cause is gone. | [16](/hostbox/guide/16-services/) |
| **Cgroup** | A group of processes with a limit on its CPU, memory, and number of processes. It decides how much they can use. | [2](/hostbox/guide/02-what-a-container-is/) |
| **CID** | A guest's number on vsock, as an address is on a network. | [5](/hostbox/guide/05-talking-to-a-guest/) |
| **Container** | Ordinary processes with a private view, a limit, and fewer rights. They share the host's kernel. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Continuous batching** | A model server lets a new request in as soon as any other finishes, not when the whole batch does. | [18](/hostbox/guide/18-gpus/) |
| **Control (a test)** | In an isolation test: the same attack with one wall taken away. It must do harm, or the test proves nothing. | [9](/hostbox/guide/09-the-wall/) |
| **Control (of a screen)** | Who may use the mouse and keyboard now: the agent or a person. | [11](/hostbox/guide/11-the-desktop/) |
| **Controller** | A loop that compares what should exist with what does, and closes the gap. hostbox's converger is one. | [14](/hostbox/guide/14-many-hosts/) |
| **Converger** | The part of `hostboxd` that reads what should exist and makes it true, one step at a time. | [1](/hostbox/guide/01-one-machines-life/) |
| **Copy-on-write** | Two owners share one copy until one of them writes. Only then is that part copied. | [6](/hostbox/guide/06-disks-that-share/) |
| **Cursor** | "Go on after this one", for a list in pages. It stays right when the list changes. | [16](/hostbox/guide/16-services/) |
| **Desired and actual** | What the database says should exist, and what the runtime says does exist. hostbox works on the difference. | [3](/hostbox/guide/03-desired-and-actual/) |
| **Display server** | The program that other programs draw through. In a hostbox desktop it is `Xvnc`, and its screen is only memory. | [11](/hostbox/guide/11-the-desktop/) |

## E to H

| Word | What it means | Chapter |
|---|---|---|
| **Egress** | Traffic that leaves a machine. | [8](/hostbox/guide/08-one-way-out/) |
| **Egress proxy** | The one program a machine's traffic can go through. It is told a name, checks it, and connects for the machine. | [8](/hostbox/guide/08-one-way-out/) |
| **Error budget** | How much failure a target allows. If 95% must be fast, it is the other 5%. | [13](/hostbox/guide/13-measuring/) |
| **Exit (VM exit)** | The moment the CPU stops running a guest and goes back to the host, because the guest did something it can't do alone. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Fencing** | Making sure that an old copy has stopped before a new one starts. | [14](/hostbox/guide/14-many-hosts/) |
| **Firecracker** | The small VMM that hostbox uses for microVMs. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Frame** | One labelled piece of a message, so that output, errors, and an exit code can share a connection. | [5](/hostbox/guide/05-talking-to-a-guest/) |
| **Free page reporting** | The guest tells the host which memory it isn't using, and the host takes it back. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **Guest** | What runs inside a machine: its programs and, in a microVM, its kernel too. | [1](/hostbox/guide/01-one-machines-life/) |
| **Hash** | A one-way fingerprint of some data. You can check a secret against it, and not get the secret back from it. | [12](/hostbox/guide/12-the-api/) |
| **Head-of-line blocking** | One lost packet holds up everything behind it, although that has arrived. | [17](/hostbox/guide/17-streaming/) |
| **Histogram** | Counters for "at most this long", from which a percentile can be worked out. | [19](/hostbox/guide/19-observability/) |
| **Hole** | A part of a file that was never written. It reads as zeros and takes no disk. | [6](/hostbox/guide/06-disks-that-share/) |
| **Host** | The computer that runs `hostboxd` and all the machines. | [1](/hostbox/guide/01-one-machines-life/) |
| **`hostbox-agent`** | The program that is process 1 in a microVM, and runs commands there. | [5](/hostbox/guide/05-talking-to-a-guest/) |
| **`hostboxd`** | The one hostbox server program. It holds the API, the database, and the converger. | [1](/hostbox/guide/01-one-machines-life/) |
| **Huge page** | A piece of memory of 2 MiB, where a normal page has 4 KiB. One page fault fills all of it. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |

## I to O

| Word | What it means | Chapter |
|---|---|---|
| **IAM role** | Permissions that a server can put on, with keys that change by themselves. | [20](/hostbox/guide/20-cloud/) |
| **Idempotency key** | A text a client makes up and sends with a request. The same key again gives the same answer, and no second machine. | [12](/hostbox/guide/12-the-api/) |
| **Idempotent** | Safe to do twice: the second time changes nothing. | [10](/hostbox/guide/10-the-host/) |
| **Image** | A read-only tree of files that machines start from. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Index** | A second, sorted copy of some columns, so that a question reads few rows. | [15](/hostbox/guide/15-databases/) |
| **Instance** | One run of a machine: a container or a microVM. The next start makes a new one. | [1](/hostbox/guide/01-one-machines-life/) |
| **Isolation level** | How much of other transactions' work one may see. Not the same as a machine's isolation. | [15](/hostbox/guide/15-databases/) |
| **Jailer** | Firecracker's helper. It puts the VMM in an empty folder, with its own user and limits, before the VMM starts. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Jitter** | Randomness added to a wait, so that callers don't all come back together. | [16](/hostbox/guide/16-services/) |
| **Kubelet** | The Kubernetes program on each computer that starts containers there and reports. | [14](/hostbox/guide/14-many-hosts/) |
| **KV cache** | The notes a language model keeps for each token so far. It fills a GPU's memory. | [18](/hostbox/guide/18-gpus/) |
| **KVM** | The part of Linux that lets a program use the CPU's support for virtual machines. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Lease** | A promise that runs out unless somebody renews it. A guest whose lease isn't renewed ends itself. | [3](/hostbox/guide/03-desired-and-actual/) |
| **Load** | How many programs run or wait to run. Far above the number of CPUs, every timing includes waiting. | [13](/hostbox/guide/13-measuring/) |
| **Lost update** | Two programs read the same value and both write. One write disappears. | [15](/hostbox/guide/15-databases/) |
| **Machine** | A name, settings, and a disk. It lasts until you delete it, whether it is running or not. | [1](/hostbox/guide/01-one-machines-life/) |
| **MCP** | The Model Context Protocol: a standard way for an agent to list tools and call them. | [12](/hostbox/guide/12-the-api/) |
| **Memory image** | A sleeping machine's memory, saved as a file. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **Metadata service** | An address on a cloud server, `169.254.169.254`, that hands out the server's keys. | [20](/hostbox/guide/20-cloud/) |
| **MicroVM** | A virtual machine with very few devices, which boots in a fraction of a second. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Migration** | A step that changes a database from an old shape to a new one. | [10](/hostbox/guide/10-the-host/) |
| **Namespace** | A private view of one thing, such as processes, mounts, or the network. It decides what a process can see. | [2](/hostbox/guide/02-what-a-container-is/) |
| **nftables** | Linux's firewall. | [8](/hostbox/guide/08-one-way-out/) |
| **OAuth** | A way to let an app act for you without giving it your key. You approve, and it gets its own. | [12](/hostbox/guide/12-the-api/) |
| **Operation** | One change you asked for, such as a start. It ends as succeeded or failed. | [1](/hostbox/guide/01-one-machines-life/) |
| **Orphan** | Something on the host that the database doesn't know, such as a disk with no machine. | [3](/hostbox/guide/03-desired-and-actual/) |
| **Overlay** | A filesystem made of read-only layers with one writable layer on top. | [2](/hostbox/guide/02-what-a-container-is/) |

## P to R

| Word | What it means | Chapter |
|---|---|---|
| **p50, p95** | Of 100 sorted timings, the one that 50, or 95, are at or under. | [13](/hostbox/guide/13-measuring/) |
| **Page fault** | The stop when a program first touches a piece of memory, while the kernel finds a real page for it. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **Page table** | The CPU's map from the addresses a program uses to real memory. A guest's memory goes through two. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **PKCE** | A trick that makes a stolen OAuth code useless: only the app that began can finish. | [12](/hostbox/guide/12-the-api/) |
| **Pod** | In Kubernetes: one or more containers that are placed, live, and die together. | [14](/hostbox/guide/14-many-hosts/) |
| **Pool** | What a host sets aside for guests to share: its CPU, memory, and disk. | [10](/hostbox/guide/10-the-host/) |
| **Prefill and decode** | A model reads the question, limited by arithmetic. Then it writes the answer, limited by memory speed. | [18](/hostbox/guide/18-gpus/) |
| **Presigned URL** | A link that carries its own permission: this file, until this time. One link can't be taken back alone. | [20](/hostbox/guide/20-cloud/) |
| **Process 1** | The first process of a system or a container. When it ends, everything in there ends. | [5](/hostbox/guide/05-talking-to-a-guest/) |
| **Reaper** | The part of `hostboxd` that stops idle machines and removes expired ones. | [1](/hostbox/guide/01-one-machines-life/) |
| **Reconcile** | Compare what should exist with what does, and take a step to close the gap. Again and again. | [3](/hostbox/guide/03-desired-and-actual/) |
| **Reflink** | A copy that shares its blocks with the original until one side writes. | [6](/hostbox/guide/06-disks-that-share/) |
| **Relay** | A program in the middle that passes messages on. The screen relay reads them too, and drops what a viewer may not send. | [11](/hostbox/guide/11-the-desktop/) |
| **Replica** | A second database server that replays the first one's log. It is not a backup. | [15](/hostbox/guide/15-databases/) |
| **Resume** | Start a suspended machine where it stopped, with its programs still running. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **RFB** | The protocol of VNC: how a viewer asks for a picture and sends keys and clicks. | [11](/hostbox/guide/11-the-desktop/) |
| **Runtime** | The part that really makes machines: `docker`, `firecracker`, or `fake`. | [1](/hostbox/guide/01-one-machines-life/) |

## S to Z

| Word | What it means | Chapter |
|---|---|---|
| **Scheduler** | The part that picks a computer for each piece of work. | [14](/hostbox/guide/14-many-hosts/) |
| **Scope** | What a token may do, and to which machines. | [12](/hostbox/guide/12-the-api/) |
| **Seccomp** | A filter on which system calls a process may make. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Security group** | A cloud firewall round one server. Answers to its own questions may come back in. | [20](/hostbox/guide/20-cloud/) |
| **Self-test** | The end of an install or an upgrade: a real machine is made, runs a command, and is deleted. | [10](/hostbox/guide/10-the-host/) |
| **Server-sent events** | An HTTP answer that never ends: news from a server to a page, one numbered event at a time. | [17](/hostbox/guide/17-streaming/) |
| **Service level objective (SLO)** | A target with a number, such as "95% of creates finish within 1 second". | [13](/hostbox/guide/13-measuring/) |
| **Slice** | systemd's name for a cgroup that holds other cgroups. All guests are in `hostbox.slice`. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Slot** | The CPU and memory that one instance may use. Given back when the instance ends. | [1](/hostbox/guide/01-one-machines-life/) |
| **Snapshot** | A saved copy of a machine's disk. It doesn't hold the running programs. | [6](/hostbox/guide/06-disks-that-share/) |
| **Supervisor** | A program that keeps other programs running. | [10](/hostbox/guide/10-the-host/) |
| **Suspend** | Save a running microVM, memory and all, to files, and end its process. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **systemd** | The supervisor on most Linux systems. It is process 1 there. | [10](/hostbox/guide/10-the-host/) |
| **Takeover** | A person takes the mouse and keyboard from an agent. Until they are handed back, the agent can't use the screen or see it. | [11](/hostbox/guide/11-the-desktop/) |
| **Tap** | A virtual network card on the host whose other end is a program, here the VMM. | [8](/hostbox/guide/08-one-way-out/) |
| **Template** | The starting point you choose for a machine, such as `base` or `desktop`. | [2](/hostbox/guide/02-what-a-container-is/) |
| **Threat model** | Who you defend against, what they can already do, and what you don't promise. | [9](/hostbox/guide/09-the-wall/) |
| **Ticket** | A key for one viewer, for one use, within 60 seconds. | [11](/hostbox/guide/11-the-desktop/) |
| **Token (of a model)** | A piece of a word. A language model reads and writes these, one at a time. Not an access token. | [18](/hostbox/guide/18-gpus/) |
| **Trace** | The tree of steps one request took, over all the programs it passed. | [19](/hostbox/guide/19-observability/) |
| **Transaction** | A group of changes that happens fully or not at all. | [15](/hostbox/guide/15-databases/) |
| **Unit** | The text file that tells systemd how to run one service. | [10](/hostbox/guide/10-the-host/) |
| **Unproven** | A verdict for "I ran, and the result can't say pass or fail". | [13](/hostbox/guide/13-measuring/) |
| **`userfaultfd`** | A Linux feature that lets one program answer another's page faults. | [7](/hostbox/guide/07-memory-sleep-and-waking-up/) |
| **Veth** | A virtual network cable with two ends, one in each namespace. | [8](/hostbox/guide/08-one-way-out/) |
| **Virtio** | A simple way for a guest to use a disk or a network card that it knows isn't real. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **VMM** | Virtual machine monitor: the ordinary program that owns a guest's memory and plays its devices. | [4](/hostbox/guide/04-what-a-microvm-is/) |
| **Vsock** | A connection between a guest and its host that needs no network. | [5](/hostbox/guide/05-talking-to-a-guest/) |
| **WAL** | Write-ahead log: SQLite writes changes to a second file first, so copying only the main file can miss some. Most databases have one, and replay it after a crash. | [10](/hostbox/guide/10-the-host/), [15](/hostbox/guide/15-databases/) |
| **WebRTC** | The browser's standard for live voice, video, and data, which may skip what is too late. | [17](/hostbox/guide/17-streaming/) |

For the exact rules behind hostbox's own words, see [the domain page of the spec](/hostbox/spec/domain/).

[Hostbox manual](/hostbox/) · [Tutorial chapters](/hostbox/tutorial/)
