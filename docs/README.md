# Hostbox manual

A Hostbox daemon runs on one host. The CLI, SDKs and MCP clients ask it to create machines, run commands and manage disks. On each start, Hostbox mounts the machine’s disk in a new Docker container or Firecracker microVM. The local simulator lets you try the API without starting either.

## Getting started

| Task | What you'll do |
|---|---|
| [Quickstart](quickstart.md) | Try the CLI on macOS or Linux without installing Docker |
| [Install and connect](../SETUP.md) | Set up a Linux host or a Mac VM and pair a client |
| [Run a machine](machines.md) | Choose between a one-off command and a workspace that keeps its files |
| [Python and TypeScript](clients.md) | Create a machine, execute a command and clean up from an SDK |
| [Local Docker trial](how-to/try-docker.md) | Run a real container on a clean development host |
| [Project overview](../README.md) | Supported environments, isolation and known limitations |

There is no published release. To build or run examples from source, [verify your checkout](../SETUP.md#check-the-source).

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

## Operating a host

| Task | Details |
|---|---|
| [Run a host](how-to/run-a-host.md) | Capacity, upgrades, rollback, access, networking and removal |
| [Troubleshooting](how-to/troubleshoot.md) | Check the connection, service and logs before changing the installation |
| [Installed files](../deploy/README.md) | Audit the systemd service, mounts and firewall |

## Everyday tasks

- [Copy files](reference/cli.md#files) or [run a background job](reference/cli.md#background-jobs).
- [Inspect a slow machine](reference/cli.md#inspect-a-slow-machine) and [check the host’s capacity](how-to/run-a-host.md#look-first).
- [Connect an MCP client](../SETUP.md#6-connect-an-mcp-client) and [choose a token scope](spec/security.md#agent-tokens).
- [Manage templates](how-to/run-a-host.md#templates), [configure outbound access](how-to/run-a-host.md#secrets-and-the-network) or [upgrade the host](how-to/run-a-host.md#upgrade-and-rollback).
- [Forward a port or open a desktop](how-to/run-a-host.md#ports-desktops-and-startup). For screen access and control, see [Desktop](spec/desktop.md).

## Quick reference

| Page | Look here for |
|---|---|
| [CLI](reference/cli.md) | Commands, file transfers, background jobs and diagnostics |
| [Configuration](reference/configuration.md) | Connection choices, config keys and environment variables |
| [Limits](reference/limits.md) | Which protections each runtime provides |
| [Glossary](guide/glossary.md) | Hostbox and Linux terminology |

## Technical specifications

These specifications describe the behavior that clients and operators can rely on.

| Page | Look here for |
|---|---|
| [Architecture](spec/README.md) | How the daemon, database and runtimes fit together |
| [Domain](spec/domain.md) | Machine states, stored records and invariants |
| [Lifecycle model](spec/lifecycle/README.md) | The checked model of every state change |
| [Runtime](spec/runtime.md) | What Docker and Firecracker each must do |
| [API](spec/api.md) | Routes, fields, error codes, the CLI, the MCP tools |
| [Hosts](spec/hosts.md) | The installer, upgrades, supported systems |
| [Security](spec/security.md) | The threat model, tokens, secrets, known gaps |
| [Isolation](spec/isolation.md) | Isolation checks, their controls and their limits |
| [Desktop](spec/desktop.md) | Screens, taking control, handing it back |
| [Operations](spec/ops.md) | The queue, the reaper, crash recovery, load tests |
| [Performance](spec/performance.md) | The targets, and how they are measured |
| [Decisions](spec/decisions.md) | What was decided, and why it stays |
| [Repo](spec/repo.md) | Which document says what, and the test that guards it |

## Development

| Task | Details |
|---|---|
| [Test a change](how-to/work-on-the-code.md) | Choose a test suite and check prerequisites |
| [Make a lab](how-to/make-a-lab.md) | Prepare a disposable Linux VM |
| [Build a release](how-to/build-a-release.md) | Produce and verify a release archive |
| [Measure performance](how-to/measure.md) | Run benchmarks and load tests |

[Contributing](../CONTRIBUTING.md) · [Repository layout](../AGENTS.md) · [Changelog](../CHANGELOG.md) · [Security reports](../SECURITY.md) · [Code of conduct](../CODE_OF_CONDUCT.md)

## Systems tutorial

[How Hostbox works](tutorial.md) follows one machine through its lifecycle, then explores isolation, storage, networking and distributed systems in 20 chapters.

## Measurements

These are records of measurements. Almost all ran in virtual machines on one Mac. Each page describes the test setup and which results are available.

| Page | The question it answers |
|---|---|
| [Performance runs](perf/README.md) | How long does it take to create a machine or run a command? |
| [Service levels](slo.md) | What holds under load? |
| [First task](perf/first-task/README.md) | How long from a bare host to an agent's first task? |
| [Journeys](perf/journeys/README.md) | Does the whole path work on each kind of host? |
| [Isolation runs](perf/isolation/README.md) | Which attacks held, on which host? |
| [Desktop cost](perf/desktop-cost/README.md) | What does a screen cost in memory and CPU? |
| [First frame](perf/first-frame/README.md) | Why does a new screen take seconds to draw? |
| [Docker density](perf/docker-density/density.md) | What does an idle machine cost? |
| [Docker create, split](perf/lima-ubuntu-24.04-nested/docker-create-split.md) | Which steps take the most time when creating a machine? |
