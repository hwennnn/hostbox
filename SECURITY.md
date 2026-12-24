# Security

This page says how to report a vulnerability, what hostbox promises, and what counts as a bug.

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

It is in active development, has no stable release, and has had no outside security review. Do not trust it with anything you could not lose.

## Report a vulnerability

Report it through [GitHub private vulnerability reporting](https://github.com/hwennnn/hostbox/security/advisories/new). Do not open a public issue. Say what you did, what happened, and what you ran it on.

This is a small project. There is no bounty and no promised response time, and only the latest `main` gets fixes.

## What hostbox promises today

[The security spec](docs/spec/security.md) has the threat model, each boundary, and every known gap. In short:

| Holds | Does not hold |
|---|---|
| `hostboxd` listens on loopback only | It runs as root on a Linux install, so a bug in it is a bug in a root process |
| Every API route needs a token, but the health check, pairing, and the sign-in pages | Anything that holds the owner token is the owner |
| An agent token has a scope, checked on every request, and ends the moment you revoke it | A prompt-injected agent does whatever its machine, its tools, and its token allow |
| A guest has no network unless you give it an allowlist, and on an install a firewall rule keeps every guest from the host and from `169.254.0.0/16`, where clouds serve credentials | A guest can send what it reads to any host on its allowlist |
| A secret stays in the proxy, and the guest holds a placeholder | A guest can spend a secret's quota, and secrets rest unencrypted in the host's database |
| Memory, CPU, and process limits, on both runtimes | A Docker disk's size, unless `/var/lib/hostbox` is its own XFS mount with project quota |

- **Docker is not a sandbox for untrusted code.** A machine shares the host's kernel, and a kernel escape reaches the host and every other machine. Run only code you would run on that host as an unprivileged user.
- **Docker on a Mac is a development setup and not a wall.** Docker Desktop's VM sits close to the Mac's files.
- **Firecracker isolation is designed, not shown.** Its attacks have passed only nested, on one arm64 Mac, and not on a bare-metal host.
- **A pass is not a proof.** `hostbox doctor --isolation` says which limits held on that host. It says nothing about a kernel bug.

## In scope

- Reaching the API without a token, doing more than a token's scope allows, or getting a token without being given it.
- A pairing code that can be guessed, reused, or stolen.
- A request or bytes from a guest that make `hostboxd` do what the owner did not ask for.
- A setting the docs say a machine runs with, and that it does not.
- A guest that crosses a boundary the [security spec](docs/spec/security.md) says holds, other than the limits above.
- A guest that reads a secret's real value, or reaches a host off its allowlist.

## Not in scope

- Anything done by a client that holds the owner token.
- A kernel or engine escape from a machine on Docker. That is a limit of Docker, and it is stated above.
- Anything on a Mac beyond a bug in hostbox's own code.
- A prompt injection, or what an agent does with the access it was given.
- Exposing `hostboxd` to a network against the docs.
- A bug in Docker, Firecracker, or the Linux kernel. Report those upstream.
