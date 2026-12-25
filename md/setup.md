# Install Hostbox and connect a client

The host runs the machines. The client is where you type commands or run an agent. They can share a computer. On a Mac, the installer runs the host inside a Linux VM.

If you just want to try the CLI, the [local quickstart](/hostbox/quickstart/) needs no system installation.

If you're setting this up for someone else, confirm which computer to use before making changes. Ask before using root or entering a password. Keep tokens private.

## Check the source

There’s no published release. Use an installation you can verify or build from a reviewed commit.

**Already installed?** You can use a verified installation without cloning. Check `command -v hostbox` against the owner's install records. Confirm the CLI and running daemon match the reviewed instructions and check the intended target. `hostbox --version` alone cannot distinguish builds. If unsure, stop before pairing, shutdown or cleanup. Never substitute a plain command for a scoped one.

**Building or doing source exercises?** Choose a revision from the [commit history](https://github.com/hwennnn/hostbox/commits/main/) and copy its full 40-character ID. If you’re setting up someone else’s host, get the approved ID directly from its owner.

Open a shell in a fresh directory. Run `read -r reviewed` on its own, paste the ID and press Enter. These commands check out that revision even if `main` has moved.

```sh
printf '%s\n' "$reviewed" | grep -Eq '^[0-9a-f]{40}$' &&
git clone --no-checkout https://github.com/hwennnn/hostbox && cd hostbox &&
git checkout --detach "$reviewed"
```

Stop on any failure, including an unavailable revision. At the checkout root, check the result. In a new shell read the ID again first.

```sh
head=$(git rev-parse --verify HEAD) && test -n "$head" && test "$head" = "${reviewed:-}" &&
changes=$(git status --porcelain --untracked-files=all) && test -z "$changes" &&
echo 'Source matches'
```

Continue only on `Source matches`. Follow the docs in that checkout. Stop on any failed step or missing required helper.

## 1. Find out which machine is which

| Where the host runs | Where to run each step |
|---|---|
| Remote Linux server | Run step 2 on the server, then steps 4 and 5 on your computer |
| This Linux computer | Run steps 2, 4 and 5 here |
| This Mac | Run steps 3 and 5 here. The installer pairs the client for you |
| Existing host | Start at step 4 on the client, then test the connection in step 5 |

Step 6 is optional. Use it to connect an MCP client.

## 2. Install on a Linux host

Check the results against the comments before installing packages.

```sh
ps -p 1 -o comm=                # systemd
stat -fc %T /sys/fs/cgroup      # cgroup2fs
uname -m                        # x86_64 or aarch64
df -h --output=avail /          # at least 20G: 1.5 for the build, 18 after it
sudo -n true                    # exits 0, or the owner must type the password
. /etc/os-release && echo $ID $VERSION_ID   # ubuntu 24.04 or 22.04, debian 12 or 13, or rocky 9.x
```

Resolve any mismatch before continuing. [Supported systems](/hostbox/spec/hosts/#supported-systems) lists the tested configurations. The installer refuses other systems without `--force`, which only the owner should choose.

Confirm Docker is configured for the intended local engine before contacting it. hostbox needs Docker 25 or newer. See what is there with `sudo docker version --format '{{.Server.Version}}'` and `snap list docker`:

- **25 or newer:** ensure `make`, `git` and `curl` are available.
- **Older, or Docker's snap:** stop and tell the owner. The installer never changes an engine that is already there, and refuses those.
- **None:** install it for the system, as below.

On Ubuntu 24.04 or 22.04, or Debian 13, whose own `docker.io` is new enough:

```sh
sudo apt-get update && sudo apt-get install -y docker.io make git curl
```

On Debian 12, whose own `docker.io` is Docker 20.10 and too old, from Docker's apt repository:

```sh
sudo apt-get update && sudo apt-get install -y ca-certificates curl make git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian $(. /etc/os-release && echo $VERSION_CODENAME) stable" | sudo tee /etc/apt/sources.list.d/docker.list
sudo apt-get update && sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin
```

On Rocky Linux 9, which packages no engine, from Docker's RHEL repository:

```sh
sudo dnf install -y dnf-plugins-core make git
command -v curl || sudo dnf install -y curl
sudo dnf config-manager --add-repo https://download.docker.com/linux/rhel/docker-ce.repo
sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin
```

[Check out and verify the source](/hostbox/setup/#check-the-source) on the build host now that Git is installed. Use a fresh checkout without an `out` directory. Stop on any failure or a server below 25. The build account needs access to the local Docker daemon. Get approval before adding it to the Docker group, which grants root-level access.

```sh
unset UV_PROJECT_ENVIRONMENT HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR HOSTBOX_KERNEL HOSTBOX_AGENT &&
test ! -e out && sudo systemctl enable --now docker &&
sudo docker version --format '{{.Server.Version}}'   # require 25 or newer
```

Run `docker version` as the build account. If it shows both client and server, go straight to the build. If the account lacks access, use an authorized build account or ask the administrator to grant access. Only with explicit approval, add the current account to the Docker group.

```sh
sudo usermod -aG docker "$USER"
```

After a group change, sign out and back in, return to the checkout and repeat the [source check](/hostbox/setup/#check-the-source). Verify that the account reaches the same local engine.

Build and install from the checkout root. The release script fetches and verifies uv.

```sh
unset UV_PROJECT_ENVIRONMENT HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR HOSTBOX_KERNEL HOSTBOX_AGENT &&
test ! -e out && docker version && make release
```

Once the build succeeds, check that `out/release/` contains a single host archive matching this system. Run the installer from the checkout root.

```sh
sudo sh out/release/install.sh --from out/release/hostbox-*.tar.gz
```

A successful first install exits with status 0 and prints `Self-test passed: a new machine ran uname -a, and is deleted.` On a host that previously ran a command, you may see `Self-test skipped:` with a reason.

**If it stopped before any change** and listed what it would change for the whole host, the host runs other work. Review the list with the owner. Only if they agree, repeat the installer command above with `--yes`.

**If `make release` refuses an old Debian snapshot**, stop. Ask the owner for a reviewed update with a current pin and repeat the source check before building again.

A failed self-test leaves the installation in place. Read the last line and run `sudo hostbox doctor` on the host. After correcting the problem, rerun only the installer with the same archive.

## 3. Install on a Mac

Use an Apple silicon Mac on macOS 13.5 or newer. Ask the owner for the whole matching `out/release/` directory, including the installer and both arm64 archives. Stop without it. The owner builds it from the checked source on Linux arm64 with curl and access to Docker 25 or newer.

```sh
unset UV_PROJECT_ENVIRONMENT HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR HOSTBOX_KERNEL HOSTBOX_AGENT &&
test ! -e out && docker version && scripts/release.sh --clients
```

On the Mac open a **fresh Bash outside the lab**, as the owner without sudo, in the copied release directory. This first install uses only the normal `$HOME/.lima`. Confirm that is the intended Lima home. Stop for a custom home, existing client, previous install or existing hostbox VM. Leave them intact.

```bash
client_identity() {
  local target folder suffix dir
  test -L "$launcher" && target=$(readlink "$launcher") || return 1
  folder=${target%/venv/bin/hostbox}
  suffix=${folder##*.}
  [[ $suffix =~ ^[a-zA-Z0-9]{8}$ ]] &&
  test "$folder" = "$HOME/.hostbox/opt/0.1.0.$suffix" &&
  test "$target" = "$folder/venv/bin/hostbox" || return 1
  for dir in "$HOME/.local" "$HOME/.local/bin" "$HOME/.hostbox" "$HOME/.hostbox/opt" "$folder" "$folder/venv" "$folder/venv/bin"; do
    test -d "$dir" && test ! -L "$dir" && test -O "$dir" || return 1
  done
  test -f "$target" && test ! -L "$target" && test -O "$target" && test -x "$target" &&
  /usr/bin/stat -f '%d:%i' "$folder" "$target" "$launcher"
}
absent() { test ! -e "$1" && test ! -L "$1"; }
test -z "${LIMA_HOME+x}" && test "$(uname -m)" = arm64 &&
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT &&
export LIMA_HOME="$HOME/.lima" &&
test ! -L "$LIMA_HOME" && ! command -v hostbox >/dev/null &&
launcher="$HOME/.local/bin/hostbox" &&
test ! -L "$HOME/.local" && test ! -L "$HOME/.local/bin" &&
absent "$launcher" && absent "$HOME/.hostbox" && absent "$LIMA_HOME/hostbox" &&
absent "$HOME/Library/LaunchAgents/hostbox.plist" &&
test -f hostbox-0.1.0-client-darwin-arm64.tar.gz && test -f hostbox-0.1.0-linux-arm64.tar.gz &&
sh install.sh --from hostbox-0.1.0-linux-arm64.tar.gz &&
export PATH="$HOME/.local/bin:$PATH" && hash -r &&
test "$(command -v hostbox)" = "$launcher" && test -x "$launcher" &&
identity=$(client_identity) && test -n "$identity" &&
listing=$("$launcher" hosts ls) &&
again=$(client_identity) && test "$identity" = "$again" &&
printf '%s\n' "$listing" | awk '
  NR==1 { header = (NF==2 && $1=="NAME" && $2=="ADDRESS") }
  NR==2 { local_host = (NF==3 && $1=="*" && $2=="local" && $3=="http://127.0.0.1:8817") }
  END { exit !(NR==2 && header && local_host) }' &&
echo 'Verified local host'
```

When you see `Verified local host`, go to step 5 and use `local` for `NAME`. This checks the new `0.1.0` directory with its eight-character suffix, the launcher and the executable before and after listing. The launcher must list only `local`, marked `*` at `http://127.0.0.1:8817`. Otherwise stop and ask the owner to check the installation before pairing or retrying.

## 4. Connect the agent's computer

On a separate computer without the CLI, [check the source](/hostbox/setup/#check-the-source) there too. You need Git, uv and Python 3.13 (uv can supply it). The uv shell installer needs `curl`. If uv is missing, follow the [uv installation instructions](https://docs.astral.sh/uv/) first. Run `uv tool install .` from the checked root. If the command is missing from `PATH`, run `uv tool update-shell` and open a new shell.

Before pairing, [verify the installed CLI and host](/hostbox/setup/#check-the-source). Stop if either build is unknown or they differ.

Use the account that will run the client. Clear inherited overrides in that shell before choosing **one** of the routes below. Stop if this fails.

```sh
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT
```

- **Linux administrator on the host.** Run `hostbox connect local` only for this account. It needs the owner token and access to the running daemon's private directory and PID lock, normally as root. The `hostbox` group can read the token but cannot verify the daemon. Keep the permissions intact. Pairing as root saves root's entry. It does nothing for another login.
- **Separate user with SSH access.** Run `hostbox connect ssh://USER@ADDR` with a trusted login allowed to run `sudo hostbox pair --host=.` on the host. The CLI runs that command over SSH. The login also needs SSH forwarding to reach the daemon. Leave off `--owner` for an agent.
- **Separate user with trusted HTTPS access.** Use this only if the owner has already configured a private HTTPS endpoint. Have the owner run `sudo hostbox pair --host=.` on the host and share the one-use code privately. Run `hostbox connect https://box.example` with the actual trusted address and enter the code at the prompt. It expires after ten minutes.

`connect local` ignores a saved remote default and refuses a conflicting host or URL. On commands that accept it, `--host .` bypasses saved hosts but still reads the environment.

Stop if pairing fails. A previous default may still be selected. If the client cannot verify the local daemon, check that it is running and that you are using its [directories and port](/hostbox/reference/configuration/#client). Check the `local` entry in `hostbox hosts ls` and unset unintended selectors. On a Mac, compare the saved VM address and channel with the current Lima loopback TCP forward before retrying. Never copy an owner token to work around a failed check.

After successful pairing, keep the entry printed after **For an MCP client**. In the steps below, replace `NAME` with the saved name printed by `connect`. On a Mac already paired by the installer, use the name verified in step 3.

Check that `hostbox hosts ls` marks the intended host with `*` and `hostbox ls --host NAME` exits 0.

## 5. Run a command

Replace `NAME` with the saved host name from step 4, or `local` on a Mac paired in step 3. This command creates a temporary machine, runs `uname -a` and deletes the machine by ID.

```sh
hostbox run --host NAME -- uname -a
```

Expect a line starting with `Linux` and exit status 0. On failure, [check the connection and service](/hostbox/how-to/troubleshoot/). Never delete an existing machine to clean up a failed create.

If you only need the CLI, you're done. [Create a workspace](/hostbox/machines/) to keep files between sessions.

## 6. Connect an MCP client

Preview the configuration changes for the same `NAME`.

```sh
hostbox connect --name NAME --add-to claude-code,codex,cursor,vscode,claude-desktop --dry-run
```

Then run the same line without `--dry-run`, naming only the clients that are installed and that the owner uses.

If a client already has another server named `hostbox`, it refuses and nothing changes in any client. Show the owner the line, and add `--replace` only when they agree. A client file that is not plain JSON or TOML is left as it is, and the line names it.

Check the saved entries.

```sh
hostbox connect --check
```

Expect exit status 0 and one line per client confirming its host answered. Where an entry would not work, the line under it, `next:`, says what fixes it. Each client reads the entry when it starts, so ask the owner to restart the ones you changed. `hostbox connect --remove-from` with the same clients undoes this step.

For manual setup, copy the entire JSON object printed by `connect` after **For an MCP client** into your client's `mcpServers` map as the value of `hostbox`. Keep the printed command and arguments together. The client starts `hostbox mcp` over stdio. For SSH pairing, its `--host` argument selects the saved SSH connection. If the entry is unavailable, use the configuration command above.

For HTTP, `http://127.0.0.1:8817/mcp` works only on the daemon's own computer or through an explicit local forward to that daemon. Use the forward's local port and an agent token for that host in the `Authorization: Bearer hba_...` header. SSH pairing alone does not put a remote daemon on that port.

To repeat the check over MCP, use the same connection throughout. Call `create_machine` with `{}`. Stop on failure. Once the new machine is running, use its returned `id` in place of `ID` for `exec` with `{"machine":"ID","cmd":"uname -a"}` and `delete_machine` with `{"machine":"ID","confirm":"ID"}`. If execution fails, clean up only that confirmed ID.

For maintenance and upgrades, see [Run a host](/hostbox/how-to/run-a-host/).
