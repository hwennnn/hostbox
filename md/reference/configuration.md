# Configuration

A client chooses a host and a credential. The daemon on that host reads `config.toml` at startup. Changing the client's settings cannot resize the host.

## Client

For commands that accept it, `--host NAME` selects a saved host ahead of `HOSTBOX_HOST`. With neither set, a nonempty `HOSTBOX_URL` selects an address directly. Otherwise the client normally uses the saved default, then local loopback. `--host .` bypasses saved hosts but still honors `HOSTBOX_URL`. Saved entries in `~/.hostbox/hosts/` contain credentials. Keep them private.

When pairing, `connect local` ignores the default host and refuses conflicting selectors. If you set `HOSTBOX_HOST=local`, an existing `local` entry must match the target. On a Mac VM the CLI checks the current Lima loopback TCP forward and verifies that any saved `local` entry uses the same VM and address.

Keep `HOSTBOX_CONFIG_DIR` and `HOSTBOX_RUN_DIR` aligned with the same daemon. After claiming its final PID, the daemon writes `hostboxd.identity` in the run directory, then `hostboxd.url`. The identity record binds the configuration directory's device and inode to the PID and numeric loopback URL. The client checks file ownership and permissions, the live `hostboxd.pid` lock and the freshness of the records.

An older daemon without an identity record can still pass verification if the URL is fresh and the config and run directories are the same or use the standard installed pair. For older split directories or a detached daemon whose URL predates its PID file, ask the administrator to plan a restart with the updated daemon during maintenance. Leave shared workloads running.

For a saved whole host at that verified endpoint, ordinary CLI commands use the readable local owner token when `HOSTBOX_TOKEN` is unset. A different saved port or an unreadable owner token leaves the CLI using the saved agent token. `hostbox mcp` uses the saved agent token even when the shell can read the owner token. SSH, Lima and machine-scoped entries never inherit the local owner token.

`HOSTBOX_TOKEN` supplies a credential. An agent token can override the token of a named host. A token alone targets loopback and can cause a refusal if the saved default points elsewhere. Name the intended host explicitly. Never put a token in a command line, issue or log.

## Daemon

A checkout normally uses `~/.hostbox/config.toml`. A Linux install uses `/etc/hostbox/config.toml`. The installer computes its own budgets. Use the [install choices](/hostbox/how-to/run-a-host/#install-choices) to resize it. The defaults below apply to a checkout.

| Section | Keys and meaning |
|---|---|
| Top level | `runtime` defaults to `docker`. An explicit runtime at startup wins. See [limits](/hostbox/reference/limits/) for `firecracker` and `fake`. |
| Top level, Docker | `cgroup_parent` puts guests in the host slice. `disk_pool` names the qualifying XFS mount for project quotas. |
| `[pool]` | `max_instances` (4), `mem_budget_mib` (2304) and `vcpu_budget` (4) bound running instances together. `max_queue` (1000) bounds waiting work. |
| `[limits]` | `max_machine_mem_mib` (2048) and `max_machine_vcpus` (2) cap one machine. `disk_budget_gib` (20) covers all disks and snapshots. |
| `[pool]` on an install | `dedicated` and `mem_mib` record sizing choices. `dirty_limits` records an opt-out from host write limits and `writes_held` records the check result. |
| `[server]` | `allowed_hosts` lists additional accepted HTTP host names. It does not open a listener. |
| `[guests]` | `first_uid` starts the host ID block for guests. Changing it under existing disks can break ownership. |
| `[isolation]` | `boundary`, `nested` and `statement` record the installer's findings. Editing them cannot strengthen isolation. |

A slot reserves guest memory plus runtime overhead. Four slots can still mean just one running desktop. See [the pool](/hostbox/spec/ops/#the-pool) and [installer output](/hostbox/spec/hosts/#what-the-installer-generates).

## Process environment

| Variable | Effect |
|---|---|
| `HOSTBOX_CONFIG_DIR`, `HOSTBOX_DATA_DIR`, `HOSTBOX_RUN_DIR` | Override the settings, persistent data and runtime directories. Linux installs use `/etc/hostbox`, `/var/lib/hostbox` and `/run/hostbox`. |
| `HOSTBOX_PORT` | Select the daemon's loopback port. Set the client address separately. |
| `HOSTBOX_LOG_LEVEL` | Select `info` (default) or `debug` for hostbox. Other values prevent startup. |
| `HOSTBOX_HUGE_PAGE_RECLAIM` | Set to `0` to disable the huge page reclaim path. |
| `HOSTBOX_MEMINFO` | Installer input carrying a memory reading taken before unpacking. |
| `HOSTBOX_LOAD_RUNTIME` | Select the runtime for the load runner's own daemon. Defaults to `fake`. |

Build inputs belong to [Build a release](/hostbox/how-to/build-a-release/). Test and benchmark settings belong to [Measure something](/hostbox/how-to/measure/).
