# Measure something

This page is each benchmark and load test: the question it answers, the command, and where its results live. The rules for honest numbers are in [performance](/hostbox/spec/performance/#keeping-it-honest).

| Question | Command | Results |
|---|---|---|
| How long is a create, a start, an exec? | `hostbox bench create-exec`, `start-exec`, `exec` | [Performance runs](/hostbox/perf/) |
| How long is a resume? | `sudo -E uv run hostbox bench resume`, on Firecracker | [Performance runs](/hostbox/perf/) |
| How fast is raw Docker, or hostbox with no engine? | `hostbox bench raw`, `hostbox bench fake` | [Performance runs](/hostbox/perf/) |
| Did my change make it slower? | `scripts/bench-compare.sh main fake` | Printed |
| What limits it? | `scripts/bench-limiter.sh create-exec`, `make bench-ceilings` | Printed |
| How slow is the CLI itself? | `uv run python scripts/cli-start.py [--cold] [TREE ...]` | Printed. Two checkouts compare |
| Does it hold under load? | `make load-spike`, `load-churn`, `load-queue`, `load-kill-api`, `load-lose-instances` | [Service levels](/hostbox/slo/) |
| How long from a bare host to an agent's first task? | `uv run python scripts/first-task.py TARGET TARBALL` | [First task](/hostbox/perf/first-task/) |
| What does a desktop cost? | `sudo /opt/hostbox/VERSION/bin/python scripts/desktop-cost.py OUT CASE` | [Desktop cost](/hostbox/perf/desktop-cost/) |
| How long until a new screen draws? | `sudo /opt/hostbox/VERSION/bin/python docs/perf/first-frame/first_frame.py RUNS` | [First frame](/hostbox/perf/first-frame/) |
| What do hostbox's write limits cost a neighbour? | `scripts/dirty-cost.sh up`, then `round`, `report`, `down` | [The dirty limits](/hostbox/spec/hosts/#the-dirty-limits) |
| How many microVMs can this host boot? | `sudo .venv/bin/python scripts/microvm-boots.py kvm LOG` | [A Mac as a host](/hostbox/spec/hosts/#a-mac-as-a-host) |

## `hostbox bench`

With `--runtime fake` or `--runtime docker` it starts a `hostboxd` of its own. Without, it drives the one at `HOSTBOX_URL` with `HOSTBOX_TOKEN`. `--out FILE` adds each run to a file.

On Firecracker, run it as root with `HOSTBOX_DATA_DIR` set too, so it can split each sample into the runtime's steps:

```sh
sudo -E uv run hostbox bench create-exec --out docs/perf/HOST/create-exec.jsonl
```

`HOSTBOX_HUGE_PAGE_RECLAIM=0` in `hostboxd`'s environment turns off the memory it asks the kernel to free before a boot, which is how to measure what that buys.

## Load tests

Each writes one run to `out/load/`, prints a verdict per target, and exits 1 on a fail. `ARGS="minutes=5"` changes a setting, and `HOSTBOX_LOAD_RUNTIME` picks the runtime. `kill-api` and `lose-instances` kill a `hostboxd` of their own, so they refuse `HOSTBOX_URL`.

To keep a run, move it to `docs/slo/runs/` in a pull request, and run `make slo` to rewrite the tables in [service levels](/hostbox/slo/).

## Scripts that touch the host

`scripts/dirty-cost.sh` starts Postgres in a container it labels, and changes four `vm.dirty_*` values, which it puts back on every exit. `round MACHINE` runs while that hostbox machine writes. `DIR` names its folder. `scripts/desktop-cost.py` makes a desktop machine and deletes it whatever fails, unless `--keep`. `--help` lists its cases.

Next: read [how the numbers are chosen](/hostbox/spec/ops/#how-the-numbers-are-chosen) before you commit one.
