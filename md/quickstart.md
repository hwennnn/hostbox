# Run your first command

The quickest way to try Hostbox is to start a local server and ask it to run `echo hello`. The CLI creates a temporary machine, prints the result and deletes the machine.

You can do this on macOS or Linux without Docker or root access. The server and database run locally. The `fake` runtime simulates the guest and understands a few commands, including `echo`.

If you already have a host, skip the simulator and [run a command on your host](/hostbox/machines/).

## Prepare a local lab

You need Bash, Git, [uv](https://docs.astral.sh/uv/) and Python 3.13, which uv can install. There's no published release yet. [Check out the reviewed source](/hostbox/setup/#check-the-source) and open a fresh Bash in the repository root.

```bash
git ls-files --error-unmatch docs/guide/lab.bash >/dev/null &&
test -r docs/guide/lab.bash && unset UV_PROJECT_ENVIRONMENT &&
test ! -L .venv && test ! -L .venv/bin && test ! -L .venv/bin/hostbox &&
uv sync --locked --reinstall-package hostbox &&
test -x .venv/bin/python && test -x .venv/bin/hostbox &&
test ! -L .venv/bin/hostbox && source docs/guide/lab.bash
```

The last line loads a few Bash functions and prints `Lab files:` followed by a new temporary directory. If that line is missing, stop here. Keep this shell open for the rest of the example.

## Start the server

```bash
lab-start && hostbox-lab status
```

Look for `runtime:    fake` and an address beginning with `http://127.0.0.1:`. The port varies. If startup fails, check `$LAB_DIR/log` before continuing.

Use `hostbox-lab` throughout. It runs the CLI with this server's address and private configuration. A plain `hostbox` command could reach a saved host instead.

## Run a command

```bash
hostbox-lab run --host . -- echo hello
```

```text
hello
```

The dot bypasses saved hosts. Everything after `--` runs in the guest. Check what’s left on the server.

```bash
hostbox-lab ls && hostbox-lab pool
```

Look for `No machines` and `0 of 4 slots`. If a machine remains, keep the lab open and inspect the error and the machine ID before cleaning up.

## Finish

```bash
lab-finish
```

This stops the server and removes the temporary directory. The checkout and its Python environment remain. If shutdown fails, keep the directory and inspect `$LAB_DIR/log`. After a successful shutdown, close this shell.

To run arbitrary Linux commands, [try Docker](/hostbox/how-to/try-docker/) or [install a host](/hostbox/setup/). To see why some files survive a restart, [follow one machine through the daemon](/hostbox/guide/01-one-machines-life/).
