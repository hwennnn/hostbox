# Run a host

Run these commands on an installed host. For a new host, start with [installation](/hostbox/setup/). If a command fails, [check the service and logs](/hostbox/how-to/troubleshoot/) or [inspect the installed files](https://github.com/hwennnn/hostbox/blob/main/deploy/README.md).

**Before pairing, shutdown or cleanup**, [verify the CLI and running daemon](/hostbox/setup/#check-the-source). Stop if either build or the selected host is uncertain.

**On an installed Linux host, use the administrator's account for owner commands.** `hostbox connect local` saves an agent token for the account running it. That account must verify the running daemon and have valid credentials. The `hostbox` group can read the token (0640), but the runtime directory (0700) and PID lock (0600) are private. Joining the group or running `sg hostbox` alone cannot pair a user.

For a separate login, use `hostbox connect ssh://USER@ADDR` with a trusted login allowed to run `sudo hostbox pair --host=.` on the host, or [pair over an existing trusted HTTPS endpoint](/hostbox/setup/#4-connect-the-agents-computer) with a code from that command. Keep the key and permissions intact.

A token with `own` scope sees only the machines it created. Its default limit is four machines. The owner can change that limit. With `HOSTBOX_TOKEN` unset, ordinary commands for a saved whole host can use the readable owner token at the [verified local endpoint](/hostbox/reference/configuration/#client). A saved host on another port keeps its agent token, as does `hostbox mcp`. On your own trusted computer, connect over SSH once with `--owner` to run `hostbox audit`, `token`, `secrets`, `set` and `open` without local `sudo`.

## Look first

| Question | Command |
|---|---|
| Which runtime and isolation settings are active? | `sudo hostbox host status` |
| What is wrong with it? | `sudo hostbox doctor` |
| Do the limits hold here? | `sudo hostbox doctor --isolation`, 12 to 18 minutes, with each row shown as it ends. The busiest row needs three slots plus one more than the CPU count, capped at the pool size. A pool with fewer than four slots cannot run that row. The check says how many machines to stop |
| How full is it? | `hostbox pool` |
| What did an agent do? | `sudo hostbox audit --token NAME --since 1d` |

## Install choices

Each goes on `sudo hostbox host install --from TARBALL`, or on `install.sh --from TARBALL`. Later runs, upgrades, and resizes keep the choice.

| Flag | Use it when |
|---|---|
| `--yes` | The host runs other work, and you agree with the list of host-wide changes it printed |
| `--dedicated` | Nothing else runs here: the pool takes all of the free disk less a reserve |
| `--pool-gib N` | You want the disk pool to be exactly N GiB |
| `--pool-mem-mib N` | You want machines to use at most N MiB in all |
| `--runtime docker` or `firecracker` | You do not want [the installer's pick](/hostbox/spec/hosts/#picking-the-runtime) |
| `--no-dirty-limits`, `--dirty-limits`, `--measure-dirty-limits` | You want the host's write-back settings left alone, set low, or measured again ([why they exist](/hostbox/spec/hosts/#the-dirty-limits)) |
| `--sha256 HEX` | The tarball is unsigned, and you checked its hash |

`sudo hostbox host resize` sizes the pool again after the host itself changes.

## Upgrade and rollback

Replace `TARBALL` with the release archive path. For `HEX`, copy only the 64 hexadecimal characters next to that filename in the trusted `SHA256SUMS` file. Omit `--sha256 HEX` if the host trusts the release signing key.

```sh
sudo hostbox host upgrade --from TARBALL --sha256 HEX
```

Running machines stay up. Check `sudo hostbox host status` and [verify the service](/hostbox/how-to/troubleshoot/) before scheduling more work.

### Roll back an upgrade

**Rollback restores the pre-upgrade database.** Review the list of affected machines, snapshots, tokens and secrets before confirming. Revoked tokens stay revoked.

```sh
sudo hostbox host upgrade --rollback
```

After rollback, check the list of disks that no longer have a database record. Review them before running `admin gc`. See the [upgrade procedure](/hostbox/spec/hosts/) for recovery after an interrupted upgrade.

## Templates

| Goal | Command |
|---|---|
| See each version, its size, and who uses it | `hostbox template ls` |
| Build one that ships with hostbox | `sudo hostbox template build dev` (or `desktop`, `agent`) |
| Build your own, on Docker | `sudo hostbox template build ID --dockerfile PATH` |
| Remove versions nothing uses | `sudo hostbox admin gc --templates`, then again with `--yes` |

A machine keeps its version when you build a newer one. `hostbox ls` marks it, and a create from its snapshot with `--template` moves the disk to the newest.

## Agent access

Choose one action at a time. In a clean administrator shell on the verified Linux host, clear inherited selectors and directory overrides first. Use the same host for all actions.

| Goal | Command |
|---|---|
| List tokens and check which names are free | `hostbox token ls --host .` |
| Create an own token under an unused name | `hostbox token create --host . laptop` |
| Revoke a specific token after confirming its ID | `hostbox token revoke --host . ID` |

Creation prints the secret once. Keep it out of logs. Owner rotation is a separate decision. Only run `hostbox token rotate-owner` to replace the host’s owner token immediately. Existing agent tokens still work.

`--machine M` narrows a token to one machine. `--all` widens it to every tool, and must expire. `--made-by NAME` on `ls` and `revoke` picks the tokens an owner credential made. [Agent tokens](/hostbox/spec/security/#agent-tokens) has the four scopes.

| Goal | Command |
|---|---|
| Act as the owner from your own computer | `hostbox connect ssh://USER@ADDR --owner`, one sudo |
| See which MCP clients would work | `hostbox connect --check` |
| Pick or forget a saved host | `hostbox hosts ls`, `hosts use NAME`, `hosts rm NAME` |

## Secrets and the network

```sh
sudo hostbox secrets set NAME --host HOST   # the value from stdin or a hidden prompt
sudo hostbox set MACHINE --allow HOST       # or --disallow HOST
hostbox egress MACHINE                      # its last connections out
```

No command shows a secret's value.

## Ports, desktops and startup

| Goal | Command |
|---|---|
| Start again after the host reboots | `hostbox set MACHINE --start-on-boot` |
| Reach a guest's port from here | `hostbox port MACHINE PORT` |
| Open the dashboard | `hostbox open`. If the page asks for a code, `sudo hostbox pair --host=.` on the host prints one |
| Wake a stopped machine | Any `hostbox exec` does, so there is no need to `start` it first |
| Watch a screen, or take it over | `hostbox desktop open MACHINE`, with `--control` |
| Save the screen as a PNG | `hostbox desktop screenshot MACHINE -o FILE` |

## On a Mac

The host is a Linux virtual machine. `hostbox up` and `hostbox down` start and stop it. `hostbox up --at-login` keeps it up and the Mac awake, and `hostbox down --at-login` undoes that. `hostbox doctor` and `hostbox host status` run inside it.

## Uninstall Hostbox

| Goal | Command |
|---|---|
| Remove hostbox and keep the data | `sudo hostbox host uninstall` |
| Remove the data too | `sudo hostbox host uninstall --purge`, which asks for the host's name |
| Purge after a plain uninstall | `sudo sh install.sh --from TARBALL --purge` |
| Remove disks and snapshots with no record | `sudo hostbox admin gc`, then with `--disks` or `--snapshots` and `--yes` |

If `hostboxd` refuses to start because its database does not say which runtime made its machines, `sudo hostbox host made-by docker` (or `firecracker`) records it.

If the service still fails, [look up the symptom](/hostbox/how-to/troubleshoot/).
