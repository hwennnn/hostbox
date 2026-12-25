# Make a lab

This page gives you a Linux machine you can break and throw away. The guide's exercises and the `docker`, `kvm`, and `isolation` tests need one. It takes about 8 minutes, most of it downloading, with a 20 GiB virtual disk. The microVM chapters, 4 to 9, need [step 5](/hostbox/how-to/make-a-lab/#5-add-firecracker) as well, which takes about 15 more minutes and uses a separate 25 GiB virtual disk. Allow space for both if you keep both labs.

[Check the source](/hostbox/setup/#check-the-source) before creating anything. Use a fresh Bash on the Mac with Lima. Stop on any failed command, unexpected target or missing helper. Keep this shell open. Each lab gets a private Lima directory. For Linux, use a new disposable Ubuntu 24.04 guest you own, skip step 1 and follow the SSH note below.

## 1. Make the virtual machine

```bash
unset lab_dir lab_id && lab_home=$(mktemp -d /tmp/hb.XXXXXXXX) && export LIMA_HOME="$lab_home" &&
limactl create --tty=false --name=my-lab --vm-type=vz --nested-virt \
  --cpus=4 --memory=4 --disk=20 --containerd=none --mount-none \
  --set='.portForwards=[{"guestIP":"0.0.0.0","guestIPMustBeZero":false,"guestPortRange":[1,65535],"ignore":true}]' \
  template:ubuntu-24.04 &&
limactl start my-lab --tty=false &&
lab_dir=$(stat -f '%d:%i' "$lab_home/my-lab") &&
lab_id=$(limactl shell --workdir / my-lab cat /etc/machine-id) &&
[[ $lab_id =~ ^[0-9a-f]{32}$ ]] && echo 'Lab created'
```

Only after `Lab created`, run `printf '%s %s %s\n' "$lab_home" "$lab_dir" "$lab_id"`. Keep that line privately with the lab type (Docker or Firecracker). Keep the directory private and exclusive.

### Return to this lab

In the original Mac shell run the block below. For a second or fresh Mac Bash, first run `read -r lab_home lab_dir lab_id` by itself and paste the recorded line for this lab. Run `export LIMA_HOME="$lab_home"`. Never reconstruct the record by looking up a VM by name. Stop on a missing record or mismatch.

```bash
same_lab_dir() {
  [[ $lab_home =~ ^/tmp/hb[.][[:alnum:]]{8}$ && ! -L $lab_home && $LIMA_HOME = "$lab_home" && -n $lab_dir && $lab_id =~ ^[0-9a-f]{32}$ ]] &&
  [[ ! -L $lab_home/my-lab ]] && current_dir=$(stat -f '%d:%i' "$lab_home/my-lab") &&
  [[ $current_dir = "$lab_dir" ]]
}
owned_lab() {
  same_lab_dir && current_id=$(limactl shell --workdir / my-lab cat /etc/machine-id) &&
  [[ $current_id = "$lab_id" ]]
}
enter_lab() {
  owned_lab && limactl shell --workdir / my-lab sh -c '
    current=$(cat /etc/machine-id) && test "$current" = "$1" && exec bash -l
  ' sh "$lab_id"
}
owned_lab
```

For re-entry run `enter_lab` and confirm you are inside the guest before any privileged work. For first setup stay on the Mac for the copy step. Keep deletion in the original shell only.

- `--mount-none` keeps your Mac's folders out of it.
- `--set` keeps the lab's ports out of your Mac. Lima forwards them by default, and the lab's hostbox would then answer at `127.0.0.1:8817`, where a real one on your Mac belongs.
- `--nested-virt` gives it a real `/dev/kvm`, for microVMs. It needs an M3 or newer. Leave it out on an older Mac, and the Docker exercises still work.

## 2. Put Docker and hostbox in it

From the verified checkout, bundle the reviewed commit, including when HEAD is detached. Keep the files private.

```bash
pack=$(mktemp -d) && git bundle create "$pack/hostbox.bundle" HEAD &&
owned_lab && limactl copy "$pack/hostbox.bundle" my-lab:/tmp/ &&
enter_lab
```

**Without Lima**, run only the first line through `HEAD`, omitting the trailing `&&`. Copy that bundle over SSH to `/tmp/hostbox.bundle` on the verified guest and log in there. Use a fresh guest with no hostbox, Docker overrides or saved hosts. Confirm its identity before using sudo.

Inside the guest, as its ordinary user, run this block for either runtime.

```bash
cd && test ! -e /etc/hostbox && test ! -e /opt/hostbox && test ! -e /var/lib/hostbox &&
test ! -e "$HOME/.hostbox" && test ! -e hostbox &&
test ! -e /usr/local/bin/hostbox-lab && test ! -e /usr/local/bin/hostbox &&
sudo apt-get update && sudo apt-get install -y docker.io git make curl jq tcpdump &&
git clone --no-checkout /tmp/hostbox.bundle hostbox && cd hostbox &&
git fetch origin HEAD && git checkout --detach FETCH_HEAD && echo "Clone ready"
```

**Verify inside the guest.** Stop unless you saw `Clone ready`. Run `read -r reviewed` separately and enter the same independently supplied full ID. Run this block before building anything.

```bash
unset verified && head=$(git rev-parse --verify HEAD) && test -n "$head" && test "$head" = "${reviewed:-}" &&
changes=$(git status --porcelain --untracked-files=all) && test -z "$changes" &&
verified=$head && echo 'Source matches'
```

Only after `Source matches`, confirm Docker uses the guest’s local engine. For Firecracker jump to the step 5 build. For Docker, install uv if missing, then use only this checkout’s executable. Docker group access grants root-level control of this guest.

```bash
test -n "$verified" && test "$verified" = "$reviewed" &&
unset HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR UV_PROJECT_ENVIRONMENT &&
test ! -e .venv && test ! -L .venv && sudo usermod -aG docker "$USER" &&
{ command -v uv || (curl -LsSf https://astral.sh/uv/install.sh -o "$HOME/uv-install.sh" && sh "$HOME/uv-install.sh"); } &&
PATH="$HOME/.local/bin:$PATH" uv sync --locked && test -x "$PWD/.venv/bin/hostbox" &&
printf '%s\n' '#!/bin/sh' 'set -eu' "test \"\$(id -u)\" = $(id -u)" \
  "exec env -i HOME=\"$HOME\" PATH=/usr/local/bin:/usr/bin:/bin HOSTBOX_URL=http://127.0.0.1:8817 \"$PWD/.venv/bin/hostbox\" \"\$@\"" > lab-wrapper &&
sudo install -m 755 lab-wrapper /usr/local/bin/hostbox-lab &&
sg docker 'docker version && /usr/local/bin/hostbox-lab template build base && /usr/local/bin/hostbox-lab up --runtime docker --detach --json > lab-start.json' &&
echo 'Docker lab ready'
```

Keep `lab-wrapper` and `lab-start.json` for chapter 14. A restarted daemon needs a fresh lab for that exercise. Use this wrapper only as the same guest user. It fixes the local endpoint and executable and drops inherited selectors. Do not continue unless you see `Docker lab ready`.

## 3. Check it

```bash
test "$(command -v hostbox-lab)" = /usr/local/bin/hostbox-lab &&
hostbox-lab create --host . --name demo &&
hostbox-lab exec --host . demo -- whoami
```

Expect `agent`. In later shells return to `~/hostbox` as the same user. For the guide’s Python tools, prepend `$PWD/.venv/bin` to `PATH`. This development setup has no disk limits, firewall rules or systemd unit. To practise an install, follow [SETUP.md](/hostbox/setup/) in a fresh VM.

## 4. Throw it away

Exit the guest. Only in the original Mac shell, with exclusive control of that lab, confirm you want to discard its entire disk. Verify the running guest before stopping it and check the same directory again before deleting. If the shell, records or identity are lost, or the VM already stopped, leave it for manual inspection. Never force deletion.

```bash
owned_lab && limactl stop my-lab &&
same_lab_dir && limactl delete my-lab
```

Without Lima, ask the provisioner to verify the original creation ID and retire only that disposable guest.

## 5. Add Firecracker

For chapters 4 to 9, use a fresh Bash on an M3 or newer Mac with Go. Repeat the source check and step 1 with `--memory=8 --disk=25`. Keep each lab’s original Mac shell separate. Build a fresh agent and bundle there.

```bash
unset HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR &&
pack=$(mktemp -d) && git bundle create "$pack/hostbox.bundle" HEAD &&
make agent AGENT_OUT="$pack/hostbox-agent" && test -s "$pack/hostbox-agent" &&
owned_lab && limactl copy "$pack/hostbox.bundle" "$pack/hostbox-agent" my-lab:/tmp/ &&
enter_lab
```

Inside this new guest, run the **guest clone block and the separate verification block in step 2**. Stop unless this guest prints `Source matches`. Skip the Docker development setup. Check the guest’s Docker engine, then build the kernel and release. The release script verifies its own copy of uv. If the pin is too old, stop and ask for reviewed source with a current pin.

```bash
unset UV_PROJECT_ENVIRONMENT HOSTBOX_OLD_SNAPSHOT HOSTBOX_RELEASE_TREE HOSTBOX_DATA_DIR &&
test -n "$verified" && test "$verified" = "$reviewed" &&
test ! -e out && test -s /tmp/hostbox-agent &&
sudo usermod -aG docker "$USER" &&
sg docker 'docker version && make kernel' &&
kernel=(out/kernel/vmlinux-*[0-9]) && test "${#kernel[@]}" = 1 && test -s "${kernel[0]}" &&
export HOSTBOX_KERNEL="$PWD/${kernel[0]}" HOSTBOX_AGENT=/tmp/hostbox-agent &&
sg docker 'sh scripts/release.sh' &&
sudo sh out/release/install.sh --from out/release/hostbox-*-linux-arm64.tar.gz \
  --runtime firecracker --dedicated --yes &&
test -x /usr/local/bin/hostbox &&
printf '%s\n' '#!/bin/sh' 'test "$(id -u)" = 0 || exit 1' \
  'exec env -i HOME=/root PATH=/usr/local/bin:/usr/bin:/bin HOSTBOX_URL=http://127.0.0.1:8817 /usr/local/bin/hostbox "$@"' > lab-wrapper &&
sudo install -m 755 lab-wrapper /usr/local/bin/hostbox-lab && sudo -i
```

Only in the new root shell, after a successful install, run this check. In later Firecracker shells, enter `sudo -i` first.

```bash
test "$(id -u)" = 0 && test "$(command -v hostbox-lab)" = /usr/local/bin/hostbox-lab &&
hostbox-lab create --host . --name demo --disk-gib 1
```

The install takes under a minute. Two of its lines matter here:

```text
Isolation: virtual machine.
This host stops every machine at its 60th microVM start since the virtual machine's boot.
```

**The trap: 60 microVMs, and then the lab dies.** Apple's hypervisor ends the whole virtual machine at about its 60th microVM in one boot ([why](/hostbox/spec/hosts/#a-mac-as-a-host)). So:

- Count your starts. A `create`, a `start`, a `resume`, and a hand-made boot are one each.
- At about 40, stop and start the lab from the Mac. That resets the count: `owned_lab && limactl stop my-lab && same_lab_dir && limactl start my-lab && owned_lab`.
- Never run the whole isolation suite in it. That is about 60 on its own.

**Two more things to know.** A machine nobody uses stops after 30 minutes. If a command can't find `demo`, run `hostbox-lab start demo`. And a guest's clock is in UTC, so its times differ from the lab's by your time zone.

The disk is small too. The pool holds 8 GiB for all disks and snapshots, so make machines with `--disk-gib 1`. The rest of the guide does.

## For the microVM tests

This separate test VM is outside the step 4 cleanup procedure. Leave its retirement to its provisioner. `scripts/lima/ubuntu-24.04.yaml` and `scripts/lima/provision.sh` make a bigger one, named `my-big-lab`, with Go, Firecracker, and what the guest kernel's build needs:

```sh
test -r scripts/lima/ubuntu-24.04.yaml && test -r scripts/lima/provision.sh &&
limactl create --name=my-big-lab --tty=false scripts/lima/ubuntu-24.04.yaml &&
limactl start my-big-lab --tty=false &&
limactl copy scripts/lima/provision.sh my-big-lab:/tmp/provision.sh &&
limactl shell my-big-lab bash /tmp/provision.sh
```

Next: go back to [chapter 2](/hostbox/guide/02-what-a-container-is/), or [pick a test to run](/hostbox/how-to/work-on-the-code/).
