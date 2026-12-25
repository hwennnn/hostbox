# Build a release

This page is how a checkout becomes a tarball you can install, and how the pinned inputs behind it move. There is no published release, so every install starts here.

## Build it

Use a fresh [checked source tree](/hostbox/setup/#check-the-source) on Linux, on the architecture you will install on. You need Git, Make, curl and access to the intended local Docker engine (25 or newer). Stop if the snapshot pin has expired and ask for a reviewed update.

```sh
unset UV_PROJECT_ENVIRONMENT HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR HOSTBOX_KERNEL HOSTBOX_AGENT &&
test ! -e out && test ! -L out && docker version && make release
```

It writes the tarball, `SHA256SUMS`, and a stamped `install.sh` to `out/release/`. It builds from `git archive` of `HEAD`, and refuses a tree with changes git does not hold.

It also builds on a host that already has hostbox, such as to build its next version. What it records of the build goes in `out/data`, not in the installed hostbox's data.

| You want | Run |
|---|---|
| Firecracker in the tarball | `HOSTBOX_KERNEL=PATH HOSTBOX_AGENT=PATH make release`, with what `make kernel` and `make agent` built |
| The Mac client too | `scripts/release.sh --clients` |
| A signature | `HOSTBOX_RELEASE_KEY=PATH make release`, which writes `SHA256SUMS.sig` |

`hostbox host install` and `hostbox host upgrade` check the signature against `hostbox/host/allowed_signers` and the host's own `/etc/hostbox/allowed_signers`, or take `--sha256 HEX` in its place. A tag runs `.github/workflows/release.yml`, which makes a draft release once every gate is green. [Releases](/hostbox/spec/hosts/#releases) has the chain of trust.

## Install it on a Mac

Follow [Mac setup](/hostbox/setup/#3-install-on-a-mac) for the arm64 build, both archives, the preflight checks and launcher verification. For a client alone, add `--client` to the installer invocation and follow [step 4](/hostbox/setup/#4-connect-the-agents-computer) instead of checking for a local VM.

Run it as yourself. `--client` stops after the client, in `~/.hostbox/opt/` and `~/.local/bin/hostbox`. Without it, the Mac becomes a host, and Lima is fetched if no `limactl` 1.0 or newer is on `PATH`.

## Move a pin

Every image, action, and tool the build uses is pinned, so each goes stale until someone moves it.

| Pin | How to move it | Then run |
|---|---|---|
| The day of Debian's packages in `base` | `scripts/snapshot-pin.sh bump`, or `bump YYYYMMDD` | What it prints |
| A container image | The index digest from `docker buildx imagetools inspect <image>:<tag>`, on every line that names it | The build that uses it |
| A GitHub action | The commit from `git ls-remote https://github.com/<owner>/<repo> refs/tags/<tag>`, with the tag as the trailing comment | |
| Firecracker | The version and both SHA-256 values in `templates/firecracker/pin`, from the release's `.sha256.txt` files | `make test-kvm` on a host with KVM |
| `uv` in the build | `uv_version` and both `uv_sha256` values in `scripts/release.sh`, inside the `uv_build` range of `pyproject.toml` | `make release` |

**The Debian day expires.** The ordinary gate warns from day 8. The release gate rejects a pin older than 14 days. So does `make release` unless you set `HOSTBOX_OLD_SNAPSHOT=1` to reproduce an old build. That override leaves out subsequent Debian security fixes. `scripts/snapshot-pin.sh day` prints the day and `check` its age. `bump` refuses a day that began less than 48 hours ago, because its indices can still change. `hostbox doctor` on an install says how old its packages are.

Next: [install it](/hostbox/setup/).
