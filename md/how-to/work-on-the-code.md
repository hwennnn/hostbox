# Test a change

If you know which test failed, pass its file to pytest. For example, to check that `CLAUDE.md` still points to `AGENTS.md`, run the following from the repository root.

```sh
uv run --locked pytest -q tests/repo/test_agents_md.py -k test_claude_md_imports_agents_md
```

Without the filename, pytest imports every test module before applying `-k`. If the result says all tests were deselected, check the spelling and the [markers](/hostbox/how-to/work-on-the-code/#the-gate). A full node ID such as `file.py::test_name` can select a test that starts a real guest. Use `--collect-only` to check what would run first.

With the locked dependencies and Python already cached, add `--offline` after `uv run` to keep uv off the network. This only affects uv. The test itself can still use the network. Run the gate once before submitting the change.

## Which check to run

| You changed | Run | Needs |
|---|---|---|
| Anything | `make gate` | Python 3.13 and Go at the version in `agent/go.mod`. Run single files while you work |
| One module | `uv run pytest -q tests/engine/test_reconcile_matrix.py` | Python only |
| The Docker runtime | `make test-docker` | A Docker engine, on a host with no hostbox installed |
| A limit or a wall | `make test-isolation`, `make test-kvm` | Root on Linux, with `/dev/kvm` for the second |
| The installer | `scripts/lima/installed-isolation.sh VM`, `scripts/lima/installed-upgrade.sh VM` | A Lima VM with nested KVM and no hostbox |
| What an owner or an agent does | `scripts/journey.sh SSH-TARGET` | An installed host |
| The site in `website/` | `npm test`, in `website/` ([more](/hostbox/how-to/work-on-the-code/#the-docs-site)) | Node 22.18+ in the 22.x series or Node 24+ |
| Speed | [Measure something](/hostbox/how-to/measure/) | |

[Make a lab](/hostbox/how-to/make-a-lab/) gives you the Linux machine.

## The gate

Use Python 3.13 and the Go version in `agent/go.mod`. Optional coverage needs Chrome for browser tests, Node 20+ for JavaScript and the TypeScript SDK, and Perl for the `needrestart` probe. The pytest summary gives reasons for skips.

`make gate` runs these three commands. The last distributes tests across four workers and keeps each marked group together.

```sh
uv run ruff check hostbox tests sdk
uv run lint-imports
uv run pytest -q -rs -n 4 --dist loadgroup -m 'not docker and not isolation and not kvm and not install and not load'
```

**Markers.** A run that names no marker and no test, such as `uv run pytest -q tests/runtime`, leaves out every test marked `docker`, `isolation`, `kvm`, `install`, or `load`. Pick them with `-m`, or name the test by its id. A run that picks a `docker` test refuses at once where `/etc/hostbox`, `/var/lib/hostbox`, or `/opt/hostbox` exists, because it would change that install.

## The docs site

`website/` builds these docs into a site. From that folder, with Node 22.18+ in the 22.x series or Node 24+:

| Command | What it does |
|---|---|
| `npm ci` | Gets what it needs, about 740 MB |
| `npm run read` | Builds the site and serves it on this computer |
| `npm run dev` | Serves it while you write, and a reload shows an edit |
| `npm test` | Tests the reading, the links, and the search |
| `npm run types` | Checks the types |
| `npm run build` | Writes the site to `out/`, then checks every page and link |

[Its README](https://github.com/hwennnn/hostbox/blob/main/website/README.md) has how to write a page, and how to publish.

## A `hostboxd` to play with

| Command | What you get |
|---|---|
| `uv run hostbox up --runtime fake` | The whole API with pretend machines, no Docker, nothing isolated |
| `uv run hostbox template build base`, then `uv run hostbox up --runtime docker` | Real containers |
| `scripts/smoke.sh fake` or `docker` | A create, an exec, and a delete on a `hostboxd` of its own, on a free port |

`HOSTBOX_CONFIG_DIR`, `HOSTBOX_DATA_DIR`, `HOSTBOX_RUN_DIR`, and `HOSTBOX_PORT` move all its state, so it can run beside another one, and `HOSTBOX_URL` points commands at it. **`hostbox down` is the exception.** On a Mac whose default host is a virtual machine, with no `hostboxd` running in `HOSTBOX_RUN_DIR`, it stops that virtual machine, whatever `HOSTBOX_URL` says. The [`hostbox-lab` function of chapter 1](/hostbox/guide/01-one-machines-life/#try-it) sets `HOME` too, which prevents it. `HOSTBOX_LOG_LEVEL=debug` prints hostbox's DEBUG lines.

## On real microVMs

```sh
make agent     # the guest binary: a plain `go build` loses its entry point
make kernel    # the guest kernel
make test-kvm  # as root, with HOSTBOX_AGENT, HOSTBOX_KERNEL and HOSTBOX_FIRECRACKER set
```

`make test-kvm` runs the runtime contract and the attacks. A Mac's Lima VM stops at its 60th microVM after each boot, so run it in parts there ([why](/hostbox/spec/hosts/#a-mac-as-a-host)).

The screen has a test of its own. It builds `desktop`, boots it on Firecracker, checks the desktop's walls, and hands control back and forth:

```sh
sudo -E .venv/bin/python -m pytest -s -m kvm tests/runtime/test_firecracker_desktop.py
```

## The attacks

| Setting | What it does |
|---|---|
| `make test-isolation` | Runs the attacks on this engine and prints each row it skips |
| `HOSTBOX_ISOLATION_CONTROLS=1` | Also runs the controls: each takes one limit away and must then see the harm. They do deliberate harm |
| `HOSTBOX_ISOLATION_STRICT=1` | An unproven row, an unshown control, or a row skipped for want of room fails the step |
| `hostbox doctor --isolation` | The contained attacks, against an install |

Against a real install, from this checkout to a Lima VM and back to nothing:

```sh
HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH scripts/lima/installed-isolation.sh VM
HOSTBOX_ISOLATION_RUNTIME=docker scripts/lima/installed-isolation.sh VM
```

It builds the release there, installs, runs every row, restarts `hostboxd` under a running machine, reboots, checks, and purges. On Docker it needs no kernel or agent, and also restarts the proxy three times. Its last line counts rows held, failed, unproven, and skipped, and controls harmed, failed, unshown, and skipped. On a Linux host, `scripts/installed-isolation.sh install|suite|doctor|booted|restart|proxy-restart|purge` is each step alone.

## Upgrades

```sh
HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH scripts/lima/installed-upgrade.sh VM [REF]
HOSTBOX_UPGRADE_RUNTIME=docker scripts/lima/installed-upgrade.sh VM origin/main
```

It builds the release at `REF` and this checkout one patch later. It installs the old one, makes a running, a stopped, and a suspended machine and a snapshot, upgrades, and checks that each kept what it had. On another boot it does the same and rolls back. Each pass purges, and the purge must leave the engine and the `vm.dirty_*` values as it found them.

| Setting | What it does |
|---|---|
| `POOL_GIB=N` | Sizes the old release's pool |
| `HOSTBOX_OLD_AGENT=PATH` | Builds the old release with that agent |
| `MAX_BOOTS=N` | Stops a pass at its Nth machine start |
| `scripts/installed-upgrade.sh build\|upgrade\|rollback\|purge` | Each step, on a Linux host |
| `scripts/installed-upgrade.sh killed finish\|rollback` | Kills the upgrade with SIGKILL at named points, then finishes it or rolls it back. For `rollback`, the old release must itself roll back an upgrade killed before its backup, or refuse with `no backup at` |

## The journeys

`scripts/journey.sh SSH-TARGET` does what a person or an agent does, against an installed host, and says ok or FAILED and the time of each step. It keeps a client home of its own and removes only what it made.

| Flag | Whose journey |
|---|---|
| none | The owner: connect, create, exec, files, snapshots. `--owner` connects with an owner credential, so sudo asks once |
| `--desktop` | An agent on `hostbox mcp` alone, driving a screen by position |
| `--browser` | An agent driving the browser by reference, and waking a suspended and a stopped machine |
| `--takeover` | An agent asks for a person, who takes control, types a password, and hands back |

`uv run pytest tests/journey` runs the same journeys against stand-ins. `HOSTBOX_JOURNEY_ADDRESS=URL/mcp HOSTBOX_JOURNEY_TOKEN=hba_... uv run pytest -s -m install tests/journey` makes the README's first run over MCP.

To rehearse an install on a server that is already busy, `scripts/lima/busy-server-e2e.sh VM [POOL_GIB]` makes a VM look rented and lived in, installs, upgrades, and purges. `--control upgrade-fails|purge-leaves|port-down` breaks one thing on purpose, so the run must fail and name it. `scripts/lima/busy-server.sh VM up|snapshot|neighbours|down` is each step ([the rehearsal](/hostbox/spec/hosts/#rehearsing-a-busy-server)).

## What single test files prove

Each file's own docstrings and names say more. Check the prerequisites above and the notes in each row.

| Area | Files |
|---|---|
| Crash safety | `tests/engine/test_crash_matrix.py`, `tests/engine/test_reconcile_matrix.py`, `tests/engine/test_mutant_paths.py` |
| Docker guests are ready before use | `tests/runtime/test_docker_users_ready.py`, `tests/engine/test_docker_users_converger.py` |
| Resume and memory on Firecracker | `tests/runtime/test_refused_resume.py`, `test_filled_memory.py`, `test_huge_page_room.py`, and on Linux `test_userfault.py` |
| Batches of runs | `tests/api/test_runs.py`, `test_runs_stream.py`, `test_runs_files.py` |
| Tokens and the trail | `tests/api/test_oauth.py`, `test_oauth_cimd.py`, `test_audit.py`, `test_audit_read.py`, `test_cookie_jar.py` |
| Logs leak nothing | `tests/api/test_logs.py`, `test_request_lines.py` |
| Waking, starting on boot, egress hints | `tests/mcp/test_wake.py`, `tests/api/test_fresh_wake.py`, `test_start_on_boot.py`, `test_egress_hint.py` |
| Template versions | `tests/api/test_older_template.py`, `test_docker_template_lookup.py` |
| An engine that refuses hostbox | `tests/api/test_engine_refusal.py` |
| Desktop control and watching | `tests/api/test_desktop_wait.py`, `test_desktop_view.py`, `test_takeover_person.py`, `tests/client/test_view_link.py`, `test_viewport.py` |
| The browser by reference | `tests/mcp/test_browser_tools.py`, `tests/api/test_browser_answer.py` |
| Web pages | `tests/web/test_rfb.py` and `tests/mcp/test_app_view.py`, which need Node. `test_screen_chrome.py` and `test_pool_script.py`, which need Chrome: `HOSTBOX_CHROME=PATH` names one, and `HOSTBOX_SHOTS=DIR` saves what the page showed |
| The CLI's start-up and its HTTP | `tests/cli/test_start_up.py`, `tests/client/test_plain.py` |
| Owner credentials and MCP clients | `tests/client/test_owner_sees_all.py`, `test_mac_renew.py`, `test_mcp_clients.py` |
| Installer details | `tests/host/test_working_copies.py`, `test_older_tmp_copies.py`, `test_image_store.py`, `test_self_test.py`, `test_small_pool.py` |

These need Docker (`-m docker`), and most need a Linux host with `sudo -E .venv/bin/python -m pytest -s -m docker FILE`:

| File in `tests/runtime/` | Proves |
|---|---|
| `test_docker_boot_probe.py` | No guest reaches the engine's resolver, even in its first moments |
| `test_docker_copy_modes.py` | Copying a disk keeps setuid and setgid modes |
| `test_docker_declared_engine.py` | An image's own `VOLUME` and healthcheck give a guest nothing |
| `test_docker_reclaim_engine.py` | `admin gc --templates` removes only hostbox's own images |
| `test_docker_desktop.py`, `test_docker_desktop_api.py` | The wall between `agent` and `desktop` |
| `test_docker_viewer.py`, `test_docker_browser.py`, `test_docker_screen_page.py` | Watching, typing, and the browser broker on a real screen |
| `test_docker_dev.py` | The `dev` template's size, build time, and four toolchain tasks |

And two elsewhere: `tests/host/test_purge_volumes.py` and `tests/host/test_one_engine.py`. `sudo .venv/bin/python -m pytest -s -m install tests/client/test_ssh_sudo.py` checks password sudo over a loopback sshd, with a temporary user it removes. For sudo-rs, `HOSTBOX_SUDO_LOG` names the file its audit messages go to.

Next: open a pull request by [the rules](https://github.com/hwennnn/hostbox/blob/main/AGENTS.md#rules-of-a-pull-request).
