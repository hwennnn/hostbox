# Contributing

hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.

This page is how to set up a checkout and get a change in. hostbox is experimental and changes fast. Open an issue before you start on anything large.

## Set up

You need [uv](https://docs.astral.sh/uv/), which fetches Python 3.13, and Go at the version in `agent/go.mod`. For optional coverage, install Chrome for browser tests, Node 20+ for JavaScript and the TypeScript SDK, and Perl for the `needrestart` probe. The [test guide](docs/how-to/work-on-the-code.md) lists checks that need Docker or a Linux host.

```sh
uv sync --locked
make gate
```

`make gate` runs the linters and the unmarked tests with four pytest workers. Read the skip reasons to see which optional checks ran. It must pass before you open a pull request. Run `make test-docker` too if you changed a Docker path.

[Test a change](docs/how-to/work-on-the-code.md) lists every other check and what it needs. For Linux or KVM on a Mac, [make a lab](docs/how-to/make-a-lab.md). To move a pinned image, action, or tool, see [build a release](docs/how-to/build-a-release.md#move-a-pin).

## Pull requests

- One issue per pull request. The next work is in [the issues](https://github.com/hwennnn/hostbox/issues).
- Stay under 350 lines added plus deleted, tests included and `uv.lock` excluded. Split bigger work into stacked pull requests.
- Write the acceptance test first, and watch it fail for the right reason.
- Leave `[skip ci]` off the last commit of a pull request. GitHub would never report `check`, and the pull request could not merge. A docs-only run takes seconds anyway.

[AGENTS.md](AGENTS.md#rules-of-a-pull-request) has the full rules, for people and agents alike.

## The spec

[docs/spec/](docs/spec/README.md) is the contract: what the code must do. A change to a field, a state, or an error code changes the spec in the same diff.

## Conduct and security

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md). Report a vulnerability as [SECURITY.md](SECURITY.md) says, and not in an issue.

By contributing, you agree that your work is licensed under the [Apache License 2.0](LICENSE).
