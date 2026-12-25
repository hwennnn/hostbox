# 9. The wall, and how you know it holds

A test says a guest couldn't exceed its process limit. How do you know the limit stopped it? The test program might have failed before it started a single process.

The hostbox isolation suite includes 22 attacks. For most of them, a second run removes one protection in a disposable lab. If the attack still fails, the first run tells you very little about that protection. Even a successful pair of runs only gives evidence about the conditions you tested.

**Allow about 15 minutes.** You'll need chapters [2](/hostbox/guide/02-what-a-container-is/), [4](/hostbox/guide/04-what-a-microvm-is/), and [8](/hostbox/guide/08-one-way-out/), and the same lab. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Four ways a process limit test can pass

A fork bomb tries to create processes until the system runs out of resources. Suppose the neighboring machine stays responsive throughout the test.

| It may have passed because | Is the wall good? |
|---|---|
| The process limit stopped it | Yes |
| The script had a typo and never ran | Unknown |
| The memory limit happened to stop it first | Not this one |
| The bomb was too small to hurt anybody | Unknown |

All four print the same green line. A security test that passes for the wrong reason is worse than none, because you stop looking.

## Threat models and control runs

**A threat model** is a list of who you defend against and what they can already do. Without it, "secure" has no meaning. hostbox's main one is short: **a program running as `agent` inside one machine, which wants to hurt the machine beside it or the host**. It may be an agent that read a hostile web page, or a package with a bad install script.

**Interference and escape are different.**

| | Interference | Escape |
|---|---|---|
| The guest | Stays inside, and takes too much | Gets out |
| Example | Fills the disk, burns every CPU | A kernel bug makes it root on the host |
| What stops it | Limits | The wall itself |
| Can a test prove it? | Mostly: run it and look | No. A test can't show that a bug does not exist |

**A control** is a word from science. To show that a medicine works, you also need people who did not take it. Here the control is the same attack with one limit removed. If it now does harm, then that limit was what stopped it. If it does **no** harm, your test was never testing that limit.

## Try it: a test, and a test of the test

You need Docker in [the lab](/hostbox/how-to/make-a-lab/), as root. This script starts processes in a container, with and without a limit, and tries two bombs: a real one, and one somebody wrote on a tired Friday. Save it as `pair.sh`:

```sh
# try NAME ATTACK LIMIT: how many processes did it start?
try() { echo "$1: $(docker run --rm $3 busybox sh -c "$2" 2>/dev/null | tail -1) started"; }

bomb='i=0; while [ $i -lt 300 ]; do sleep 2 & i=$((i+1)); echo $i; done'
weak='i=0; while [ $i -lt 30 ]; do sleep 2 & i=$((i+1)); echo $i; done'

try "bomb, limit on " "$bomb" "--pids-limit 64"
try "bomb, limit off" "$bomb" ""
try "weak, limit on " "$weak" "--pids-limit 64"
try "weak, limit off" "$weak" ""
```

```console
# bash pair.sh
bomb, limit on : 63 started
bomb, limit off: 300 started
weak, limit on : 30 started
weak, limit off: 30 started
```

Look only at the lines with the limit **on**. "63 started, no harm" and "30 started, no harm" both pass. Now look at the pairs. The first pair changes when the limit goes away, so the limit did it. The second pair doesn't change. **It never tested anything**, and only the control knows.

**Now the real one.** hostbox's own fork bomb does the same, with a neighbour to protect. It needs a lab made with [steps 1 to 3 only](/hostbox/how-to/make-a-lab/#1-make-the-virtual-machine), where hostbox is not *installed*, so it can't run in the microVM lab. Make a second one, or just read on. It takes a minute:

```console
$ test -x /usr/local/bin/hostbox-lab && sudo env PATH=$PATH HOSTBOX_ISOLATION_CONTROLS=1 pytest -q -s -m isolation tests/isolation -k fork_bomb
Fork bomb {'spawned': 509, 'stopped': 11, 'max': 1} {'neighbour_runs': 146, 'neighbour_p95_before_s': 0.1585, 'neighbour_p95_during_s': 0.0914, ...}
.Fork bomb {'spawned': 600, 'stopped': None, 'max': 0}
.
2 passed, 425 deselected, 1 warning in 62.62s (0:01:02)
isolation: 1 held, 0 failed, 0 unproven, 0 skipped; controls: 1 harmed, 0 failed, 0 unshown, 0 skipped.
```

The Docker test fixture creates `/run/hostbox` only when it is missing. It removes only empty directories it created. If it warns about remaining user ID claims, leave them in place. A running machine may still need them.

| | With the limit | The control |
|---|---|---|
| Processes started | 509 | 600, all it asked for |
| What stopped it | 11, the kernel's "try again" | Nothing |
| The kernel's own count of refusals | 1 | 0 |
| The machine beside it | Answered 146 times. 95 of 100 answers came within 0.09 s, against 0.16 before the attack | Not measured |

The `isolation:` line is the one to read: `1 held`, **and** `1 harmed`. Harm is good news here.

**The same bomb in a microVM.** `demo` runs on Firecracker. Start 300 processes in it, and count from both sides. This needs two shells, the second while the first still runs:

```console
# hostbox-lab exec demo -- 'i=0; while [ $i -lt 300 ]; do sleep 20 & i=$((i+1)); done; echo $i started; ls -d /proc/[0-9]* | wc -l; wait'
300 started
357
# cat /sys/fs/cgroup$(cut -d: -f3 /proc/$(pgrep -x firecracker)/cgroup)/pids.current
3
```

The guest has 357 processes. The host has 3 threads, and they are Firecracker's own. (The `pids.max` of 64 from chapter 4 is for those, not for the guest.) No limit of ours stops this bomb, so there is none to remove, and no control. hostbox calls such a row **structural**: the property comes from what a virtual machine *is*.

## How the isolation suite scores each attack

```mermaid
flowchart LR
    A[attacker machine] -->|the attack| L{{the limit}}
    T[the test] -->|1. did the limit fire?| L
    T -->|2. still answering, not slowed?| N[neighbour machine]
    T -->|3. still healthy? can it stop the attacker?| H[hostboxd]
    L -.->|"control: this one removed"| N
```

| Piece | Where |
|---|---|
| The attacks | [`attacks.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/isolation/attacks.py), and what a microVM needs in [`microvm.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/isolation/microvm.py) |
| The pairs | [`test_attacks.py`](https://github.com/hwennnn/hostbox/blob/main/tests/isolation/test_attacks.py): `test_fork_bomb_is_contained`, `test_fork_bomb_harms_without_pids_limit` |
| Taking one limit away | [`weaken.py`](https://github.com/hwennnn/hostbox/blob/main/tests/isolation/weaken.py) |
| The rule that every attack has both | [`test_matrix.py`](https://github.com/hwennnn/hostbox/blob/main/tests/isolation/test_matrix.py), which fails if one is missing with no reason written down |

**The product has no off switch.** A setting such as `disable_limits=true` would itself be a hole. So `weaken.py` sits between hostbox and Docker, or Firecracker, and removes one field from the request on its way out. For the fork bomb, that is all of `"pids": without("PidsLimit")`.

**The 22 attacks**, in groups ([the full table](/hostbox/spec/isolation/#the-attacks)):

| Group | Rows | The question |
|---|---|---|
| Use up something shared | 1 to 8, 16 to 18 | Can one machine take the processes, memory, disk, CPU, or counters of another? |
| Reach somewhere | 9 to 12, 20 | The metadata address, a neighbour, the host, the Docker socket, the agent |
| Get more power | 13 to 15, 21 | Kernel settings, risky system calls, becoming root, a hook that somebody else runs |
| Die | 19 | Does a machine that crashes take anyone along? |
| From the host's side | 22 | Can an ordinary process on the host read the proxy's memory, where secrets are? |

**Five answers, not two.** "Passed" hides too much, so a row says one of these:

| Verdict | Means |
|---|---|
| `held` | The limit fired, and nobody else was hurt |
| `failed` | It didn't hold, **or the attack never ran** |
| `unproven` | It ran, and this host was too noisy to tell |
| `skipped` | It couldn't run here, with the reason |
| `not applicable` | This runtime has nothing to attack |

An attack that didn't run counts as a failure and never as a pass. Of all the rules here, that one is the easiest to copy into your own tests.

On an installed host, `sudo hostbox doctor --isolation` runs the contained half. It never runs a control, because a control does real harm. **Don't run it in the microVM lab:** it starts nearly 60 microVMs, and [the lab dies at 60](/hostbox/how-to/make-a-lab/#5-add-firecracker).

## Why a missing firewall passed the test

**The wall was gone, and the test passed.** Row 9 asks whether a machine's proxy can reach the metadata address. Somebody deleted hostbox's firewall table to see the row fail. It held.

Chapter 8 has the clue. The connection was **refused at once**: the packet had gone all the way there, and nobody was home. With the firewall it **times out**. The test accepted any error as proof. (A guest with no network gets the third kind, *unreachable*. That is fine, and it is a different check.)

| The connect says | It means | Before | Now |
|---|---|---|---|
| Connected | No wall | failed | failed |
| Refused | **No wall**, and nobody home today | held | failed |
| Timed out | The firewall dropped it | held | held |

On a cloud server somebody *is* home at that address, and hands out keys.

**The control that did no harm.** Row 14 checks that a guest can't make a user namespace. The control switches off Docker's seccomp filter, and the guest then must succeed. On Debian 13 it still failed. A second wall that nobody had counted, AppArmor, refuses it there too ([the run](/hostbox/perf/isolation/)). So on that system the row can't say whether seccomp works. It holds, and its control is reported as `unshown`. Two walls are better than one, and you should still know which one you tested.

**The attack that was too polite.** Row 17 uses up file descriptors. On a stock Linux host, its control stopped at 1,024 and looked harmless. Any process may raise that number for itself, up to a hard limit of 524,288. The test hadn't, and an attacker would. Now it does.

The lesson in all three: when a security test passes, ask *what else could have made it pass*.

## What is not proven, and what is not stopped

hostbox keeps [a numbered list of known gaps](/hostbox/spec/security/#known-gaps), 25 today. These matter most:

| Gap | In plain words |
|---|---|
| **Docker shares your kernel** (1) | One Linux bug that a guest can reach, and it has the host. No test can show there is no such bug. Run only code there that you'd run yourself |
| **Firecracker is "designed, not shown"** (10) | The attacks held on it, with every control it has, but only on Arm, nested under one Mac. Not on Intel or AMD, and not on bare metal |
| **An allowed host can receive your data** (3) | The list says where, not what |
| **A secret can be used, though not read** (2) | A stolen machine can spend that account's quota until it stops |
| **hostboxd is root** (9) | It parses bytes that guests wrote. A bug there is a bug in root. systemd narrows what that root may do |
| **A disk limit needs XFS** (4) | An install makes one. Docker Desktop has none, so one machine can fill the disk |

"Designed, not shown" is an unusual thing to say about your own product. The other choice is to say "secure" and let the reader find the asterisk.

## When to repeat isolation tests

**Why not just trust the settings? They are documented.** Because row 7 failed with the documented one. A CPU quota on the whole group made everybody stall together when it ran out. Only an attack with neighbours showed it. A different setting made the shares fair, and on a very busy host the row can still fail ([the runs](/hostbox/spec/isolation/#what-was-measured-and-what-was-not)).

**Why not run the attacks once, before a release?** The wall depends on the host: its kernel, its filesystem, its AppArmor. That's why `doctor --isolation` ships with the product. *Your* host is the one that counts.

**Why not hire somebody to break in?** That is worth doing as well, and it answers another question. A person finds the attack nobody thought of. The suite makes sure the 22 known ones stay fixed.

**What it costs.** The full suite with controls needs a machine you can throw away, and it takes the better part of an hour. Timing rows are noisy on a busy host, which is why `unproven` exists.

## Check yourself

1. A row says `held`, and its control says `harmed`. What do you know?
2. A contained test holds, and the control shows no harm. Name two very different explanations.
3. Somebody says "we ran 22 attacks and none got out, so escape is impossible". What is wrong with that?

<details>
<summary>Answers</summary>

1. That this limit stops this attack, on this host. That is all, and it is a lot.
2. The attack is broken or too weak, like the `weak` bomb or row 17's. Or a second wall stops it as well, as AppArmor did.
3. The suite shows that known limits work. An escape uses an unknown bug, and nothing you run can show that there are none. What you can do is choose how much code a guest can reach, which is why the microVM wall is the stronger one.

</details>

You have now seen the whole of one machine, from the outside to the CPU. Pick the wall you trust least, read [its row](/hostbox/spec/isolation/#the-attacks), and try to think of a way its test could pass with the wall gone.

**Next:** [10. The host](/hostbox/guide/10-the-host/): the computer under all of this, and how it survives upgrades and power cuts.
