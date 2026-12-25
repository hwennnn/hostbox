# Changelog

This page records every notable change to hostbox. The form follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). hostbox has no release yet, so it makes no versioning promise.

## 0.1.0 - Unreleased

### Added

- `hostboxd`, the HTTP API, the `hostbox` CLI, and `hostbox mcp`, on the `fake` and Docker runtimes.
- Machines with lasting disks, a scheduler for slots, exec, files, and background jobs.
- The Firecracker runtime, with its guest agent, kernel, and root filesystems. The installer picks it on a KVM host whose test microVM boots, from a tarball built with the guest kernel and agent.
- The installer: `make release` builds a tarball, and the stamped `install.sh` installs it on a Linux host with Docker.
- Host uids of its own for each machine and, on a Linux install with `/var/lib/hostbox` as its own XFS mount with project quota, a size, inode, and I/O limit for each disk.
- The attacks on Docker: `make test-isolation` and `hostbox doctor --isolation`.
- The attacks on Firecracker, and its CPU, drive, and file limits: `make test-kvm` and `hostbox doctor --isolation`.
- An allowlist of hosts for a machine's network, through a proxy that holds the real value of each secret.
- Agent tokens with scopes, a trail of what each did, and sign-in to `/mcp` with OAuth.
- The desktop: a screen an agent drives and a person can watch and take over, and the browser by reference.
- Suspend and resume on Firecracker, snapshots, forks, and batches of runs.
- A Mac as a host, through a Linux virtual machine, and `hostbox connect` for other computers and for MCP clients.
- The templates `dev`, `desktop`, and `agent`, and the owner's own from a Dockerfile.
- Upgrade, rollback, uninstall, and purge, and signed checksums when the release is built with a key.
- The Python and TypeScript SDKs, and the dashboard.

### Known gaps

- Docker is not a sandbox for untrusted code, and Firecracker isolation is designed, not shown. See [SECURITY.md](SECURITY.md).
- On a Linux Docker install, disk limits hold only when `/var/lib/hostbox` is its own XFS mount with project quota. Elsewhere a disk's size is a target, and the install says so.
