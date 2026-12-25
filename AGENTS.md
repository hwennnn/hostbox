# Working on hostbox

This page is for an agent starting work in this repo: the commands, the layout, and the rules of a pull request.

hostbox is self-hosted computers for agents. The next piece of work is in [the issues](https://github.com/hwennnn/hostbox/issues). The contract, and how each part works, is [docs/spec/](docs/spec/README.md). Every other document is on [the map](docs/README.md).

## Commands

```sh
uv sync --locked
make gate                 # the three commands below
uv run ruff check hostbox tests sdk
uv run lint-imports
uv run pytest -q -rs -n 4 --dist loadgroup -m 'not docker and not isolation and not kvm and not install and not load'
uv run pytest -q tests/host/test_self_test.py    # one file, while you work
make test-docker
make test-isolation
make test-kvm
make agent
make kernel
make release
scripts/smoke.sh fake
uv run hostbox up --runtime fake
```

- For one test, give pytest the file before `-k`. With `-k` alone pytest imports the whole suite. A node ID can opt into a live test. Check its markers first.
- **Which test to run, and what each needs:** [Test a change](docs/how-to/work-on-the-code.md).
- **Benchmarks and load tests:** [Measure something](docs/how-to/measure.md).
- **Releases and pinned inputs:** [Build a release](docs/how-to/build-a-release.md).
- **An installed host's commands:** [Run a host](docs/how-to/run-a-host.md).
- **A Linux machine to break:** [Make a lab](docs/how-to/make-a-lab.md).

Three things that surprise people:

- A run that names no marker and no test leaves out every test marked `docker`, `isolation`, `kvm`, `install`, or `load`.
- A `docker` test refuses to run on a host where `/etc/hostbox`, `/var/lib/hostbox`, or `/opt/hostbox` exists. Use a machine with no hostbox.
- A plain `go build` of `agent/` loses its entry point. `make agent` builds it.

## Layout

- `hostbox/domain/`: types, the error registry, capabilities, and the lifecycle reducer. It imports no other layer.
- `hostbox/store/`: SQLite truth for intent: compare-and-swap, slots, events.
- `hostbox/engine/`: the converger, the reaper, and the reconciler.
- `hostbox/runtime/`: the runtime interface and each runtime.
- `hostbox/host/`: reads a host, plans its pool, and installs, upgrades, and removes hostbox on it.
- `hostbox/egress/`: `hostbox-egress`, the proxy that is a guest's one route out, on the standard library alone, its Dockerfile, and the settings and networks hostbox runs it with.
- `hostbox/isolation/`: the attacks and the lab that runs them, on `hostbox/client`, for the tests and `hostbox doctor --isolation`.
- `hostbox/api/`: the HTTP API.
- `hostbox/desktop/`: who holds each desktop's controls, in memory.
- `hostbox/web/`: the dashboard page `hostboxd` serves at `/`, the viewer of a desktop's screen at `/m/<machine>/screen`, their stylesheet, the dashboard's one script, and the viewer's two, `screen.js` and the RFB decoder `rfb.js`.
- `hostbox/client/`: the one way in for the CLI, the MCP server, the benchmark, and a harness. It imports nothing of the server.
- `hostbox/cli/`: the `hostbox` command, on `hostbox/client`.
- `hostbox/mcp/`: `hostbox mcp`, every control as a tool, on `hostbox/client` and nothing else, and the screen view it serves to a chat that shows MCP Apps, `screen.html` and `screen.js`.
- `hostbox/bench/`: `hostbox bench`, the scenarios and the comparison behind the regression gate.
- `sdk/python/`: `hostbox-sdk`, imported as `hostbox_sdk`, a Python client of the HTTP API on `httpx` alone, with its tests, which the gate runs against the real API on the `fake` runtime.
- `sdk/typescript/`: `hostbox-sdk`, an ES module with its types for Node 20 and newer, a TypeScript client of the HTTP API on `fetch` alone, with its tests, which the gate runs under `node --test` against the real API on the `fake` runtime, or skips with the reason when no `node` 20 is on `PATH`.
- `hostbox/daemon.py`: `hostboxd`.
- `hostbox/dirs.py`: where the config, the data, and the pid file are, for the daemon and the client.
- `agent/`: `hostbox-agent`, the Go binary that is process 1 in a microVM.
- `templates/`: the `base` image, the `dev`, `desktop`, and `agent` images on it, the guest kernel, and the Firecracker pin.
- `install.sh`: the preflight and the handover to `hostbox host install`.
- `deploy/`: the runbook for a Linux host.
- `scripts/`: the smoke test, release scripts, benchmarks and a Linux VM for contributors.
- `tests/`: one folder per package. `tests/repo/` checks these documents, and `tests/journey/` makes the README's first run.
- `docs/README.md`: the map of the docs.
- `docs/guide/`: chapters that teach how hostbox works, for its owner.
- `docs/how-to/`: one page per job: test a change, make a lab, build a release, run a host, measure.
- `docs/reference/`: the CLI, configuration and runtime limits.
- `docs/spec/`: what the code must do, and how the parts fit.
- `docs/perf/`: committed benchmark runs, and the table `hostbox bench table` makes from them.
- `website/`: the docs as a site, built from `docs/`, `README.md`, and `SETUP.md`. [Its README](website/README.md) has the commands.

## Rules of a pull request

1. Do one issue. An issue too big for one pull request splits into stacked ones.
2. Write the acceptance test first. Run it and watch it fail for the right reason.
3. Stay under 350 lines added plus deleted, with tests and without `uv.lock`.
4. Name the issue in the pull request, so that merging closes it.
5. Add no field, state, or error code that the spec lacks. To change one, change the spec in the same diff.
6. Every control over a computer is an MCP tool. A pull request that adds a route adds its MCP tool in the same diff.
7. Mark any test that needs more than Python: `docker`, `isolation`, `kvm`, `install`, or `load`. An acceptance test stays unmarked.
8. Change `AGENTS.md`, `README.md`, or a page of `docs/` in the diff that makes it wrong. A change that adds a command adds it to its page in `docs/how-to/`.

Say so in the pull request when it touches a high-risk path:

- `hostbox/runtime/docker.py`, `hostbox/runtime/firecracker.py`
- `hostbox/host/**`, `install.sh`, `templates/**`
- `hostbox/egress/**`, `hostbox/api/auth.py`, `hostbox/api/pair.py`
- `tests/isolation/weaken.py`

## Ask a person first

Do not touch a host you were not given, publish anything, or spend money without a person's approval.
