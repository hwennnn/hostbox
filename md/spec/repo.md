# Repo

The [manual](/hostbox/) covers daily use and administration. The [tutorial](/hostbox/tutorial/) explains how things work. Start with `AGENTS.md` if you’re changing the code. The tables below list which files to update with each change and how to check them.

## The documents

| Document | For | Says |
|---|---|---|
| `AGENTS.md` | An agent starting work in this repo | How to run the gate, where things are, the rules a pull request must keep, and where to find the next piece of work |
| `CLAUDE.md` | Claude Code | `@AGENTS.md`. It imports the file above, so there is one set of instructions and not two |
| `README.md` | A person who just arrived | What hostbox is, how to install and try it, and what it does and does not promise |
| `docs/reference/` | Someone using hostbox | Commands, settings and limits, with links to the contract |
| `docs/spec/` | An implementer, a reviewer, and anyone learning how it works | What the code must do, with the diagrams of the running system. [The first page](/hostbox/spec/) has the whole picture |
| `SETUP.md` | Operators | Installation, pairing and verification |
| `docs/README.md` | Users and operators | Tasks, command reference, specifications and measurements |
| `docs/quickstart.md`, `docs/machines.md`, `docs/clients.md` | CLI and SDK users | Executable examples for the simulator or a connected host |
| `docs/tutorial.md`, `docs/guide/` | Readers learning how the system works | Chapter sequence, lab requirements, experiments, expected output and links to the implementation |
| `docs/how-to/` | Anyone with a job to do | One page per job: test a change, make a lab, build a release, run a host, measure |
| `deploy/README.md` | Someone repairing a Linux host | Each installed file and how to check it |
| `docs/perf/`, `docs/slo.md` | Anyone checking a number | Committed runs, and the targets set from them |

## `AGENTS.md`

For an agent with no memory of this repo. It is read at the start of every session, so every line costs something each time.

- At most 150 lines (a choice, enforced).
- Commands first: the three gate commands, `make test-docker`, `make test-isolation`, how to start `hostboxd` on the `fake` runtime. Every other command is on its page in `docs/how-to/`, which this file links to and does not repeat.
- The layout: one line per top-level package.
- The rules of a pull request: one issue, the acceptance test first and failing, the size limit, the markers, which paths are high-risk, and that a route ships with its MCP tool in the same diff ([api](/hostbox/spec/api/#mcp-tools)).
- Where the next work is: the GitHub issues. Where the contract is: `docs/spec/`.
- What an agent must not do without a person: touch a host it was not given, publish anything, spend money.
- No explanation of how hostbox works. A link to the spec instead.

It names no model and no vendor. Any agent reads it. `CLAUDE.md` exists because Claude Code looks for that name.

## `README.md`

The root `README.md` is at most 150 lines. Start with the pitch, warning, links and a complete example with output. Explain why and what it does, then give the install, quick start, when to use it, security, known limitations, next steps, help and license.

No badges beyond CI and license. No roadmap prose. No marketing. Every command in it has been run. It states only what is built: a feature that is still an issue is not in the README. The tests check the order, the length, and the security claims, and review checks the rest.

## Diagrams

Diagrams are Mermaid, in the Markdown file that uses them. GitHub renders them, the source is text, and a diff shows the change. No image files, and no diagram that lives in a drawing tool.

- [The spec's first page](/hostbox/spec/) has the architecture diagram.
- A diagram shows one thing. If it needs a legend, it is two diagrams.

## Who updates what

| Document | Updated by | When | Gate test, all in `tests/repo/` and unmarked |
|---|---|---|---|
| `AGENTS.md` | The pull request that changes a command, a path, or a rule | Same diff | `test_agents_md.py::test_commands_exist` runs each `make` target and script the file names with `--dry-run` or checks that it exists. `::test_is_short` fails above 150 lines. `::test_claude_md_imports_agents_md` |
| `docs/how-to/` | The pull request that adds or changes a command | Same diff | `test_agents_md.py::test_how_to_commands_exist`, for each `make` target and script a page names |
| `docs/guide/` | The pull request that makes a chapter wrong | Same diff | The links, in `test_hygiene.py`. Review checks the rest |
| `README.md` | The pull request that changes the install, the layout, or the architecture | Same diff | `test_readme.py` for the order, the badges, and no piped root install. `test_security_claims.py` for what it says about Docker and Firecracker. `test_hygiene.py::test_readme_is_at_most_150_lines` |
| `docs/reference/` | Someone using hostbox | Commands, settings and limits, with links to the contract |
| `docs/spec/` | The pull request that changes behavior | Same diff | `tests/domain/test_spec_sync.py` for error codes and states. `tests/mcp/test_route_coverage.py` for routes and tools. `tests/isolation/test_matrix.py` for the attack table. `tests/perf/` for the cost counts. `tests/repo/test_spec.py` for the rules at `POST /mcp` and the tests they name |
| `docs/perf/README.md` | Generated | When a run is committed | `tests/perf/test_perf_index.py::test_table_matches_runs` |
| Every tracked file | | | `test_hygiene.py`: no private reference or word from how the repo was made, no process file, and every relative link and `#anchor` in a tracked Markdown file points at something that exists |

The tests check what a machine can check: that a file exists, has its parts, and names things that are real. Whether a page reads well is for review.

## What does not go in the repo

- Planning files, scratch notes, and status reports from an agent session. The issues and the pull request carry that.
- A second copy of a rule. One home, and links to it.
- Anything about a person's employer, other projects, or accounts.

## Public repo standard

These rules apply to every change.

**README.** As [above](/hostbox/spec/repo/#readmemd).

**Files.** `LICENSE` (Apache-2.0), `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `CHANGELOG.md`, `AGENTS.md`, `.github/ISSUE_TEMPLATE`, and `.github/pull_request_template.md`.

**Backlog.** Public GitHub Issues, one per known gap, short.

**First run check.** `test_hygiene.py` fails on a private reference, a dead doc link, or a README over its limit. A fresh agent, given only `README.md` on a clean VM, must get from nothing to an exec. What it trips on gets fixed.
