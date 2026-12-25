# The spec

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

This folder is the contract. For everyday use, see the [quick reference](/hostbox/#quick-reference). The contract covers what the code must do, and how the running system fits together. To learn how it works, start with [the guide](/hostbox/guide/01-one-machines-life/) instead. [The map](/hostbox/) lists everything else.

hostbox gives an agent a computer that its owner controls. A machine is a Linux environment with a disk that lasts, limits that hold, and optionally a screen a person can watch and take over. The owner [builds and installs hostbox](/hostbox/setup/) on a Linux machine they control, then connects their agents. Each install has one owner and is reachable only by that owner.

[The first run](/hostbox/spec/hosts/#the-first-run) is the place to start, and [what is cut](/hostbox/spec/hosts/#what-is-cut-from-v1) is its other half. An implementer works from this folder one change at a time.

## Who it is for

- **An owner's agents.** Anyone who installs hostbox gets machines for their own agents: one per task, made from a template or a snapshot and deleted after, or one long-lived machine with a browser that stays signed in.
- **A harness.** One machine per run. Many runs queue for a few slots.

## What it is not

- Not a service. No tenants, no signup, no billing, no hosted offering, no abuse defense, and no public port. One install, one owner. The owner lets other agent clients in with tokens they can revoke, and that makes no accounts. v1 has no public address ([D9](/hostbox/spec/decisions/)).
- Not a marketplace for compute. An owner's machines are for the owner's agents.
- Not a replacement for an agent CLI. It is where one runs.

## The shape

```mermaid
flowchart TD
    subgraph clients[Clients, on the host or on another computer]
        CLI[CLI]
        MCP[MCP tools]
        DASH[dashboard]
        HAR[a harness]
    end
    clients -->|HTTP on 127.0.0.1:8817.<br/>Owner token, or an agent token at /mcp.<br/>From another computer: Tailscale or an SSH tunnel| API

    subgraph hostboxd[hostboxd, one process per host]
        API[API handlers]
        REAP[reaper]
        CONV[converger]
        REC[reconciler]
        DB[(SQLite: machines,<br/>operations, slots.<br/>The truth for intent)]
        API -->|write intent| DB
        REAP -->|write intent| DB
        CONV <-->|reads, commits| DB
        REC <-->|reads, repairs| DB
    end

    CONV -->|Runtime interface, 25 methods| RT
    REC --> RT
    subgraph RT[One runtime per host]
        FC[firecracker<br/>where /dev/kvm works]
        DK[docker<br/>everywhere else]
        FK[fake<br/>tests]
    end

    RT --> HOST
    subgraph HOST[Host]
        S1[slot 1: instance of machine A, disk A at /data]
        S2[slot 2: instance of machine B, disk B]
        S3[slot 3: free]
        ST[machine C, stopped: disk C only]
        Q[machines D to Z, queued for a slot]
    end
```

A **machine** is the durable thing: an identity, settings, and a disk. An **instance** is one run of it, and is disposable. A **slot** is the host capacity an instance reserves. Stopping a machine frees its slot and keeps its disk, so a few slots serve many machines.

Three choices carry the design:

1. **The database is the truth for what should exist. The runtime is the truth for what does.** A reconciler compares them. It destroys compute it does not know and never deletes a disk it does not know.
2. **The runtime is behind one interface from the start**, because the gate cannot reach Docker and needs a fake one. A runtime declares what it can do, and one test file checks every claim. The installer picks the runtime for a host, and nothing above the interface knows which one it got.
3. **The API does not pretend.** Docker cannot save memory to disk, so `suspend` on Docker is refused, not turned into a stop. A host on Docker says in plain words that its machines share a kernel.

## The five bars

| Bar | Where it is specified | What proves it |
|---|---|---|
| One command on any Linux machine, and within seconds agents plug in | [Hosts](/hostbox/spec/hosts/) | The `install` CI job on a new machine, with two timed bars |
| A strong sandbox: one instance cannot interfere with another or crash it | [Isolation](/hostbox/spec/isolation/) | 22 attacks, each with a test that must fail when its limit is removed, or a stated reason it has none |
| Performance within seconds on one machine, with scale benchmarks to show it | [Performance](/hostbox/spec/performance/) | `hostbox bench`, committed runs, and a regression gate with three layers |
| A repo for agents and for people | [Repo](/hostbox/spec/repo/) | Gate tests on the to-do, the agent instructions, private references, and the links |
| Every control over a computer is a very good MCP tool, so an agent drives work end to end | [API](/hostbox/spec/api/#mcp-tools) | A gate test that fails when a route has no tool or a tool has no route, and a scripted agent that creates a machine, works in it, reads files, watches and drives the desktop, and deletes it, through MCP alone |

None of the five is met today. Code is landing piece by piece, and [the issues](https://github.com/hwennnn/hostbox/issues) say what is next.

## Pages

| Page | What it answers |
|---|---|
| [Domain](/hostbox/spec/domain/) | The vocabulary, the records, the 11 states, and 19 numbered rules with their tests |
| [Lifecycle](/hostbox/spec/lifecycle/) | The TLA+ model, what TLC checked, the generated chart, and four broken variants |
| [Runtime](/hostbox/spec/runtime/) | The interface, what pause and fork mean on each runtime, and what each can do, with measurements |
| [API](/hostbox/spec/api/) | Every route, field, and error code. The CLI. The MCP tools: one for every control, the routes that have none and why, and what a refusal tells an agent |
| [Hosts](/hostbox/spec/hosts/) | The install: one script, what it checks, installs, and generates, how it picks the runtime and sizes the pool, the connect line, upgrade and uninstall, EC2 and cloud-init. The first run on a VPS and on a Mac, releases and how they are verified, and what is cut from v1 |
| [Security](/hostbox/spec/security/) | The threat model, the boundaries, agent tokens, the three ways to reach the MCP address, credentials, egress, and the known gaps |
| [Isolation](/hostbox/spec/isolation/) | The attack suite: 22 attacks, the limit that stops each on each runtime, and the tests |
| [Performance](/hostbox/spec/performance/) | The numbers to hit, what gets there, how the benchmark runs, and the regression gate |
| [Desktop](/hostbox/spec/desktop/) | Watching, taking control, handing it back, and how control is enforced |
| [Operations](/hostbox/spec/ops/) | The pool and queue, the reaper, reconciliation, crash recovery, metrics, the dashboard, load tests, and how targets are chosen |
| [Repo](/hostbox/spec/repo/) | The documents, who updates each, and the gate tests |
| [Decisions](/hostbox/spec/decisions/) | The decisions and design rules that bind the code |

## What is measured and what is not

Numbers in this spec are one of three kinds, and each says which.

- **Measured** on a machine the page names: a Mac running Docker Desktop, a GitHub runner with nested KVM, or a Linux virtual machine. That covers Docker lifecycle timings, the exec round trip, creates per second in a burst, SQLite commit times, Firecracker with no hostbox code in the path, the model-checking results, and what a guest with hostbox's Docker settings can and cannot do.
- **Cited** from the Firecracker project, AWS, or another project's documentation, with the source named.
- **A guess**, marked as one, with what replaces it.

Firecracker through hostbox's runtime has run only on arm64, nested under Apple's hypervisor on one Mac, where the attack suite with its controls ran against an installed host. Not verified at all: Firecracker through hostbox's runtime on amd64, on bare metal, on EC2, or nested under any other hypervisor.

## Start here

Read this page, then [decisions](/hostbox/spec/decisions/). Everything else is reference for whoever builds a piece of it.
