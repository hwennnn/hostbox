<img src="website/app/icon.svg" width="72" height="72" alt="">

# hostbox

[![CI](https://github.com/hwennnn/hostbox/actions/workflows/check.yml/badge.svg?branch=main)](https://github.com/hwennnn/hostbox/actions/workflows/check.yml?query=branch%3Amain) [![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

Hostbox runs Linux machines for agents on your own hardware. Use a fresh machine for a single command, or keep a workspace on disk between sessions.

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

[Docs](https://hwennnn.github.io/hostbox/) · [Quickstart](docs/quickstart.md) · [Manual](docs/README.md) · [Systems tutorial](docs/tutorial.md) · [Security](SECURITY.md)

## One task in a machine

With a [verified connection](SETUP.md#check-the-source) and the base template installed, [check the selected host](docs/reference/configuration.md#client). The following command uses that host.

```sh
hostbox run -- echo hello
```

The CLI creates a temporary machine, prints `hello` from the guest and deletes that machine by ID. If you don't have a host, the [quickstart](docs/quickstart.md) runs the same command against a local simulator.

## Why

A test suite can start from a clean image on every run. An agent working on a repository for several days needs a different setup. It should be able to stop for the night, release the CPU and memory, then pick up the same checkout in the morning.

## What it does

- `create` gives the machine a disk. Files under `/data` survive `stop` and `start`. Running processes and files in `/tmp` disappear on stop.
- `exec` runs a command on an existing machine. Use `jobs` for work that needs to outlive the connection.
- `snapshot` saves a disk. `fork` creates a separate machine from a stopped one.
- A host can store more machines than it can run. When every slot is in use, new work waits in a queue.

## Install

There's no published release yet. [Check out the source](SETUP.md#check-the-source) to build Hostbox.

- [Linux server](SETUP.md#2-install-on-a-linux-host) or [Mac with Lima](SETUP.md#3-install-on-a-mac) for a persistent host.
- [Local Docker trial](docs/how-to/try-docker.md) for a disposable development machine.
- [Separate client](SETUP.md#4-connect-the-agents-computer) for an existing host. Run `uv tool install .` from the matching checkout.

## Quick start

For a first run on a laptop, use the [local quickstart](docs/quickstart.md). The commands below check an installed Linux host.

Confirm the CLI and running host match [the reviewed build](SETUP.md#check-the-source) before pairing. On an installed Linux host, run this **in the administrator's own shell** with access to the daemon's private runtime directory and owner token. Group membership alone is insufficient. For another account, [pair over SSH or trusted HTTPS](SETUP.md#4-connect-the-agents-computer).

```sh
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT &&
hostbox connect local && hostbox run --host . -- echo hello
```

`connect` saves the address and an agent token under `~/.hostbox/hosts/` and prints the new default name. The dot bypasses saved hosts. This check runs as the owner. Expect `hello`.

For an agent, [configure the MCP client](SETUP.md#6-connect-an-mcp-client). Keep all three calls on that connection. Stop if creation fails. Replace `ID` below with the returned running machine's `id`.

<!-- first-run -->`create_machine` with `{"name": "demo"}`, then `exec` with `{"machine": "ID", "cmd": "echo hello"}`, which answers `hello` in `guestOutput.stdout`, then `delete_machine` with `{"machine": "ID", "confirm": "ID"}`<!-- /first-run -->.

## When to use hostbox

| If you need | Start with |
|---|---|
| One command in a disposable container you trust | Docker alone |
| Several agents sharing a limited pool on your own host | hostbox with a queue and one machine per task |
| A proven boundary for hostile code | Neither runtime here has that evidence. Choose a system evaluated for that threat |

## Security

- Docker containers share the host kernel. A guest that exploits a kernel vulnerability could gain access to the host. The rule for development and installed hosts is the same. **If you’re on Docker, run only code you would run on that host as an unprivileged user.**
- Each microVM boots a separate kernel. Treat Firecracker isolation as designed, not shown across platforms. The isolation tests have run only on arm64 under Apple’s hypervisor on one Mac.

### Access and resource limits

- `hostboxd` listens on loopback only. Another computer comes in over SSH or Tailscale.
- An agent token has a scope, checked on every request. `hostbox mcp --machine` holds only a token of that one machine.
- Memory, CPU, and process limits hold between machines, and no guest reaches the Docker engine.
- A guest has no network unless you make it with `--egress allowlist`. Then its one way out is a proxy that reaches only the hosts you name, and holds the real value of each secret.

### Risks to account for

- Anything that holds the owner token is the owner, and `hostboxd` runs as root on an install.
- A prompt-injected agent is not contained. It can call every tool it was given.
- A guest with an allowlist can send what it reads to any host on it, and spend the quota of its secrets.
- The database keeps each machine's last 200 command lines in plain text.

On an installed host, `sudo hostbox doctor --isolation` runs the attacks on your own install and says which limits held, in 12 to 18 minutes. The [number of slots needed](docs/how-to/run-a-host.md#look-first) depends on the CPU count and pool size. A skipped check cannot count as a pass. No attack can show that a kernel has no bug. [Security](docs/spec/security.md) has the threat model and every known gap.

## Known limitations

- **Disk size** on Docker is a limit only where `/var/lib/hostbox` is its own XFS mount with project quota. The installer makes one unless something is already there. Without it, a Docker machine can fill the disk it is on. Firecracker uses a fixed-size guest disk. [Compare the limits](docs/reference/limits.md).
- **Suspend** needs Firecracker. Docker cannot save memory.
- **Firecracker** needs a tarball built with [its kernel and agent](docs/how-to/build-a-release.md), and a host where a test microVM boots. Otherwise you get Docker.
- **Hosts.** It has run on Ubuntu 22.04 and 24.04, Debian 12 and 13, and Rocky Linux 9, on arm64 only, as virtual machines on one Mac. Never on amd64 or bare metal.

## Next steps

[Manage a workspace](docs/machines.md), [write a client](docs/clients.md) or [follow a machine through the daemon](docs/guide/01-one-machines-life.md).

## Help and contributing

[CONTRIBUTING.md](CONTRIBUTING.md) has the setup and the rules.

Do not open a public issue. [SECURITY.md](SECURITY.md) says how to report one privately.

## License

[Apache-2.0](LICENSE).
