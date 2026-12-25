# 13. Measuring: is it fast, and how would you know?

In five consecutive runs, creating machines took at least twice as long at the end of the test as at the beginning. A fix removed an unnecessary scan of old database rows. The slowdown stayed.

How would you tell whether the code got slower or the computer got busier? You'll compare repeated measurements, see what the slowest requests cost, and look at what else was running on the host.

**Allow about 14 minutes.** You'll need the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it). No Linux lab required. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Was the change really 30 milliseconds faster?

You change a function. A create took 190 ms before, and it takes 160 ms now. Good news?

| It may be faster because | Was it your change? |
|---|---|
| Your change works | Yes |
| The first run filled a cache | No |
| A video call ended between the two runs | No |
| Creates vary by 60 ms, and you got a lucky one | No |

All four look the same from one number. So before "is it faster?" comes "how much does it move when I change *nothing*?"

## The idea: look at the shape

**A percentile answers "how bad is it for most people?"** Sort all the timings. The **p50**, or median, is the one in the middle. The **p95** is the one that 95 of 100 are at or under. It is the bad day that everybody has now and then.

**Rare gets common when you repeat it.** An agent's task may take 20 steps. If each has a 5% chance to be slow, the chance that at least one is slow is 1 − 0.95²⁰, which is 64%. The p95 of one step is the normal experience of the whole task.

**Noise is not random dirt.** It has causes: other programs, a cold cache, a disk that decides to sync. You can't remove it, so you design around it:

| Trap | What helps |
|---|---|
| One lucky run | Many samples, several runs, and report the range |
| The computer got busier half way | Take turns: A, B, A, B, not all of A and then all of B |
| The first one is always slow | Throw the first away, and say so |
| It got faster because it did nothing | Check the answer, not only the time |

**A waiting line explodes before it is full.** Half busy feels fine. 95% busy feels broken. The next exercise shows why nobody runs a system at 100%.

**An SLO is a promise with a number.** Say "95% of creates finish within 1 second". The words: the thing you measure is a *service level indicator*, the target for it is a *service level objective* (SLO), and the 5% you allow is the *error budget* ([Google's SRE book](https://sre.google/sre-book/service-level-objectives/)). Without one, "slow" is a mood.

## Try it: the average lies

Two services, 20 timings each. Save as `tail.py` in a new private directory (run `work=$(mktemp -d) && echo "$work"` first and keep this shell open). It uses hostbox's own percentile function:

```python
from hostbox.bench.report import percentiles

a = [100] * 20                    # always the same
b = [50] * 18 + [550, 550]        # usually fast, sometimes awful
for name, ms in (("a", a), ("b", b)):
    p = percentiles(ms)
    print(f"{name}: average {sum(ms) / len(ms):.0f}  p50 {p['p50']:.0f}  p95 {p['p95']:.0f}  max {p['max']}")
```

```console
$ uv run python "${work:?make the directory first}/tail.py"
a: average 100  p50 100  p95 100  max 100
b: average 100  p50 50  p95 550  max 550
```

Same average. By the median, `b` is twice as good. By the p95, it is five times worse. Neither number is wrong, so report both.

## Try it: fill up a line

One worker, jobs that take 1 unit of time on average, and people who arrive at random. Save as `queue.py` in the same directory:

```python
import random
from hostbox.bench.report import percentiles

random.seed(1)
for busy in (0.5, 0.8, 0.9, 0.95):
    clock = free_at = 0.0
    waits = []
    for _ in range(200_000):
        clock += random.expovariate(busy)          # somebody arrives
        start = max(clock, free_at)                # they wait if it is taken
        waits.append(start - clock)
        free_at = start + random.expovariate(1.0)  # a job takes 1 on average
    p = percentiles(waits)
    print(f"{busy:.0%} busy: average wait {sum(waits) / len(waits):5.1f}  p95 {p['p95']:5.1f}")
```

```console
$ uv run python "${work:?make the directory first}/queue.py"
50% busy: average wait   1.0  p95   4.6
80% busy: average wait   4.0  p95  13.8
90% busy: average wait   9.4  p95  31.1
95% busy: average wait  17.8  p95  54.5
```

From 90% to 95% busy you gain a little work, and everybody waits about twice as long. That is worth knowing before you plan for a full host. When hostbox's pool is full, new machines wait in a line you can see (`hostbox pool`), and the ones that run keep their memory.

## Try it: measure hostbox, honestly

`hostbox bench` starts a private `hostboxd` for itself, so nothing of yours is touched. This is five runs of 20 commands each, on the fake runtime. **Nothing changes between the runs:**

```console
$ "${lab_env[@]}" .venv/bin/hostbox bench exec --runtime fake --runs 5 --samples 20 2>&1 | grep -v busy
bench: exec ok, p50 5.9 ms, p95 24.8 ms, load 39.6
bench: exec ok, p50 6.1 ms, p95 8.4 ms, load 39.6
bench: exec ok, p50 3.6 ms, p95 5.4 ms, load 39.6
bench: exec ok, p50 4.7 ms, p95 6.8 ms, load 39.6
bench: exec ok, p50 3.1 ms, p95 3.9 ms, load 39.6
bench: percentiles p50 over 5 runs: median 4.7 ms, range 3.1 to 6.1
```

The p95 goes from 24.8 to 3.9 ms with the same code. If the first line were "before" and the last one "after", you would celebrate a change that does not exist.

The `load` says why. It counts the programs that run or wait to run (on Linux, those that wait for the disk too). Here it was about 40, far more than this laptop has CPUs, because other work was going on. The lines I filtered out say it in words: `Every timing here includes time queued for a CPU.`

**Now a load test**, with targets to pass. Twenty creates in 30 seconds, still on the same busy laptop:

```console
$ env -u HOSTBOX_URL -u HOSTBOX_LOAD_RUNTIME make load-spike
load: spike create_to_ready_p95_ms 390.364 against 20 fail
load: spike exec_p95_ms 63.724 against 4.9 fail
load: spike queue_wait_p95_ms 334 against 1000 pass
load: spike errors 0 against 0 pass
load: spike orphans 0 against 0 pass
load: spike invariant_violations 0 against 0 pass
```

(I cut the last lines. `make` ends with an error when a target fails.)

Two targets missed, one of them by twenty times. Is hostbox broken? Look at which lines passed. The three that must be **0** are 0: nothing failed, nothing leaked, no rule broke. A busy computer makes things late. It doesn't make them wrong. So counts are good evidence even here, and times are evidence of nothing until the laptop is quiet.

Your numbers will differ. On a quiet computer all targets may pass. If a count is nonzero or you never see the verdicts, investigate before blaming the timing.

The benchmark starts and stops its own daemon. This chapter never calls `lab-start`, so skip `lab-finish`. In this same shell, remove just the two scripts and the empty directories you made. If a directory is not empty, inspect it before doing anything else.

```bash
rm -- "${work:?check the script directory}/tail.py" "$work/queue.py" &&
rmdir "$work" "${LAB_DIR:?check the lab directory}"
```

## How hostbox sets performance targets

```mermaid
flowchart LR
    Q[a question] --> R[5 runs or more,<br/>sides taking turns]
    R --> C{any error, or a<br/>wrong answer?}
    C -- yes --> X[no percentile at all]
    C -- no --> P[p50, p95, the range,<br/>the load]
    P --> S[split into steps:<br/>where did it go?]
    S --> L[name the limiter]
```

| Rule | Why |
|---|---|
| Each timed command prints a secret word that the client made up | A command that was skipped can't pass as a fast one |
| A run with one error reports the error, and no time | A failure is often very quick |
| Raw Docker is timed beside hostbox | It is the floor. What is above it is hostbox's own cost |
| Two builds are compared in turns, by [`bench-compare.sh`](https://github.com/hwennnn/hostbox/blob/main/scripts/bench-compare.sh) | A change in the computer's load hits both |

**How a target is made.** Run the test five times. Take the *worst* p95, add a quarter, round up. A test recomputes every target from the saved runs, so nobody can quietly edit one. For things like errors, the target is 0. These are [hostbox's service levels](/hostbox/slo/). They guard hostbox against itself in tests. They are not a promise to a customer, because hostbox isn't a hosted service. They also come from one Mac, and the page says "provisional" on every table.

**There is a third verdict.** Between `pass` and `fail` there is `unproven`: "I ran, and the result can't carry a verdict". [Chapter 9](/hostbox/guide/09-the-wall/) used it for attacks. Here it means, for example, that the computer's load moved too much during the run.

## A busy disk and a slow image lookup

**A slowdown that wasn't there.** A load test made and deleted machines for three minutes. In five runs of five, the last half minute was 2 to 3.4 times slower than the first. It looked like a leak, and the first suspect, scans over old rows, was real. It was fixed. **The slowdown stayed.**

Then came eleven more runs, with the load of the Mac written beside each. The ratio went from 0.41 to 5.31, and it followed the *Mac's* load up and down. The five bad runs had simply started while other work was starting.

And what were those creates waiting for? The disk. On a quiet Linux machine with the data in memory, the slowdown was gone, and the CPU time of each create never changed. hostbox's part in it: each cycle wrote about 490 KiB to add 3.7 KiB to the database, so a busy disk hurt it more than it had to.

| Before | Now |
|---|---|
| Judge the times | Record the load in each window too. If it moved and the times got worse, the verdict is `unproven` |
| Look for a leak in milliseconds | Count the work: how many steps does SQLite take? |

The second row is the useful trick. A count doesn't care how busy the computer is. Reading the pool took 683 SQLite steps with 10 deleted machines in the database, and 80,283 with 2,000. That was a real fault, plain on any laptop, and it was fixed.

**Nobody knew where 400 ms went.** On an installed Docker host, a create took 614 ms, twice its target. Guesses pointed at Docker, which does do a lot. Then every step was timed. **One call took 495 ms**: listing the images, to find the template. It asked for all of them, unnamed build leftovers too, and threw most away.

| Create to first command, p50 | Before | After | Docker alone |
|---|---|---|---|
| No network | 614 ms | 262 ms | 87 ms |
| With an allowlist | 841 ms | 441 ms | 233 ms |

The fix was small. Finding it needed the split, and the floor beside it.

## Why not the obvious way

**Why not report the average?** It mixes two different stories into one that happened to nobody, as `b` showed.

**Why not let every pull request fail when it is 5% slower?** On a shared machine, noise is larger than 5%. The check would cry wolf, and people learn to press "run again". hostbox's bench job reports, and blocks nothing until its own noise has been measured.

**Why not average the p95 of five runs?** A percentile is a position in a sorted list. The average of five positions is not a position in the combined list. Keep the raw timings, or give the median of the runs with their range.

**Why not just buy a quiet server to measure on?** For final numbers, you should. No target here has been confirmed on one yet, and the pages say that. But your users' computers are not quiet, so learning to read noise is worth more than avoiding it.

## Check yourself

1. You have 6 samples. What does the p95 mean?
2. A colleague ran the old build ten times before lunch and the new one ten times after. The new one is 20% faster. What do you ask?
3. A load test on a busy laptop shows late answers and one leaked machine. Which of the two do you act on today?

<details>
<summary>Answers</summary>

1. It is just the slowest of the six. Say "max of 6" instead, or take more samples.
2. To run them again in turns, old, new, old, new, and to write down the load. As it is, "after lunch" is also a difference.
3. The leaked machine. A count that must be zero is evidence at any load. The late answers need a quiet computer or a comparison in turns.

</details>

**Next:** you have been through all of hostbox. To test yourself, pick one row of [the service levels](/hostbox/slo/), and explain to somebody what it measures, where its target came from, and what would make it lie. Then go wider: [14. From one host to Kubernetes](/hostbox/guide/14-many-hosts/) starts the second part, about the systems around a tool like this one. The [glossary](/hostbox/guide/glossary/) has every word in one place.
