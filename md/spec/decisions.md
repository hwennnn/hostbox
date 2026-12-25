# Decisions

These bind the code. A pull request that goes against one changes this page in the same diff. An owner's own choices, such as which runtime a host uses, are installer flags and config, and [hosts](/hostbox/spec/hosts/) has those.

| # | Decision | Why it stays |
|---|---|---|
| D1 | The gate runs with no Docker socket. Docker is proven in CI and by `make test-docker` | A test with the socket can mount a developer's home directory |
| D2 | Only `/data` survives a stop. The root filesystem comes from the template on every start, and system packages go into a template | One rule on every runtime, a read-only root, and a template upgrade with nothing to migrate |
| D3 | The docs and the CLI lead with one shared long-lived machine for an owner's own agents, and one machine per run for a harness. The API serves both | Runs must not read each other's work, and a person signs in once on a long-lived machine |
| D4 | No real credential enters a guest, and `delivery: "env"` stays disabled | A compromised guest could otherwise read a long-lived token that works from anywhere |
| D5 | The agent cannot see the screen while a person holds control | A person can type a password or a code during a takeover |
| D6 | Keep the repository public and have a person publish each draft on GitHub Releases. A release ships only when `check`, `docker`, `isolation`, `install`, and `kvm` are green on the tag. `install.sh --from <tarball>` stays for a host with no network. [Releases](/hostbox/spec/hosts/#releases) has the design | Strangers run the installer as root, so it must be readable and its files verifiable |
| D7 | The installer exposes nothing unless asked. `--expose` runs `tailscale serve --bg 8817`, inside the tailnet only, and without it the installer prints the SSH line and the words `hostbox host expose`. It never installs Tailscale, never logs in, and never runs `tailscale funnel` | A tool should not change what another person's network reaches because it found Tailscale running, and no install may open a public port |
| D8 | Memory is hard and CPU is weighted: `vcpus` is a ceiling, and machines share by equal `cpu.weight`. `cpu_share` is 8, a guess until the scale runs. `cpu_share = 1` gives every machine a whole CPU | A whole CPU per machine caps an 8-vCPU host at 7 machines with two thirds of its memory empty |
| D9 | v1 publishes nothing to the internet: tailnet and SSH only. `hostbox host expose --public` for `/mcp` alone is written and not built, and building it needs the owner's approval | A bug reachable before the token check would be reachable by anyone, in a process that runs as root |
| D10 | The license is Apache-2.0 | It carries a patent grant, and Firecracker and Lima use the same license, so the bundle has one set of terms |

## Design rules

Each of these keeps a shape that looks easy to change and is not.

| Rule | Why it stays |
|---|---|
| One `hostboxd` manages one host. For two hosts, run two | A control plane and a host agent would add a protocol and a second copy of state that can drift |
| The converger derives each step from what exists, not from where the last run stopped, and runs as a loop in the process | That is why a crash needs no recovery code. An operation is a function of the machine row and the runtime's list |
| SQLite in WAL mode | One process writes |
| Commit the slot row before the instance exists | The other order breaks two rules of the [lifecycle model](/hostbox/spec/lifecycle/) |
| Instances carry `install_id` labels, and each guest has a dead-man lease. Nothing ties an instance to the API process | An instance has an agent's work in it, so a restart of `hostboxd` must not kill it |
| `suspend` on Docker is refused with `409 unsupported_on_runtime`, and the API has no freezer | A frozen container keeps its memory, so calling that a pause would let a caller believe a slot was freed |
| The exec route on a stopped machine is `409 machine_not_running`, and only a client wakes it | Waking needs a slot, which may mean a queue inside a request that was meant to be quick. A tool or the CLI that wakes it waits in the open, through start or resume |
| `POST /v1/machines/{id}/fork` makes up to 5 machines from a stopped one in one operation: a snapshot nobody keeps, N disks from it, N creates. The runtime reports `copyOnWrite` in its capabilities. On a filesystem with reflinks a fork is a metadata copy; elsewhere it is a full copy, and the operation says so | A fork of a running machine would need a snapshot of a running disk, and `live_snapshot` is false on every runtime. N forks in one request cost one snapshot, not N |
| Jobs are a client convention over exec, with no server routes | Job state lives on the machine's disk, so it survives a restart of `hostboxd` with no server code |
| No host directory is mounted into a machine. Code moves as git bundles through the file API | A host path is state outside the machine, and Firecracker cannot do it |
| No Docker in a guest on the Docker runtime | It needs privileges that undo the isolation |
| Commands run through the Engine API's exec or the guest agent, not SSH | SSH needs a daemon, keys, and a port in every guest |
| The dashboard is server-rendered HTML from `hostboxd` | No build step in the gate, no second process, and nothing extra for an installer to ship |
| One shell script installs, on every platform, and hands over to `hostbox host install` | A package or template per platform is a second code path that only that platform exercises |
| The installer picks Firecracker where a test microVM boots and Docker otherwise, and says which wall that is | The choice has a right answer on each host, and `--runtime` and `--require-vm` override it |
| The connect line holds a one-use pairing code, never the token | On a cloud instance the installer's output goes to a boot log the cloud's API serves |
| `hostboxd` runs as root on Linux in v1, with systemd limits | Every jailer, loop-device, and firewall call needs root. A small root helper is the first thing to revisit after v1 |
| The pool is computed from `MemAvailable` at install time | A table of instance types knows nothing about what else runs on the host |
| A latency gate compares two builds on one runner, never a stored number | On shared runners the difference between days is larger than the regressions worth catching |

## Open

- Whether a public address is ever built is open, and D9 holds until the owner says otherwise.
- `hostbox host expose --public` would serve clients whose requests come from a vendor's servers, which [sign in](/hostbox/spec/api/#signing-in-at-mcp) with the authorization server in `hostboxd`.
