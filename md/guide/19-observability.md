# 19. Observability: asking a system you can't stop

A request to create a machine took 4.6 seconds. Did it spend that time waiting for a slot, looking up an image or starting the guest? By the time you hear about it, everything is fast again.

Metrics show when requests slowed down. Logs record individual events. A trace can show where one request spent its time. hostbox supplies metrics, logs and request IDs. It keeps up to a day of per-machine samples in memory, with no built-in tracing or alerts. You'll use separate tools in the lab to investigate.

**Allow about 14 minutes.** You'll need chapters [13](/hostbox/guide/13-measuring/) and [16](/hostbox/guide/16-services/), and [the lab](/hostbox/how-to/make-a-lab/), steps 1 to 3. Step 2 includes `jq` and `curl`. You can skip step 5. [Glossary](/hostbox/guide/glossary/)

## Reconstructing a slow request

| You have | You can say |
|---|---|
| Nothing | "I can't reproduce it" |
| Logs only | "Here are 40,000 lines from this morning" |
| Metrics too | "From 9:10 to 9:25, creates took five times longer, and the line for a slot was empty" |
| A trace of one slow request | "4.1 of its 4.6 seconds were spent listing images" |

You can't add the evidence afterwards. It must have been collected before you knew the question.

## Counters, histograms, labels and traces

**A counter only goes up.** "Requests so far: 80,412." Alone it tells you nothing. The *difference* between two moments does, and a lost reading in between costs you nothing. When the program restarts, it begins at 0, and the tool must notice.

**A histogram is a set of counters.** One for "10 ms or less", one for "50 ms or less", and so on. From them you can work out a percentile, for any time span, over many servers together. You couldn't do that with ready-made p95s ([chapter 13](/hostbox/guide/13-measuring/#why-not-the-obvious-way)). The price: the answer is only as fine as the *buckets*.

**A label is a multiplier.** `requests{route, status}` with 30 routes and 10 statuses is 300 series, each one held in memory and written to disk. Add a label with the user's id, and it is 300 for each user. That is **cardinality**, the usual way to kill a metrics server. [Prometheus's own advice](https://prometheus.io/docs/practices/naming/#labels) is: no ids, no e-mail addresses.

**A trace is a tree of spans.** Each step writes "I am part of request X, my parent is Y, I began here and took this long". For that to work, every program must pass X on. There is [a standard header for it](https://www.w3.org/TR/trace-context/), and [OpenTelemetry](https://opentelemetry.io/docs/concepts/signals/traces/) is the usual library.

## Try it: watch hostbox from outside

Prometheus asks a program for its numbers every few seconds and keeps them. **Do all of this in a disposable Docker lab.** Start with a fresh lab just after step 3, with its original daemon and `demo` running. Return through the lab page’s verified guest login as the same user. Keep one Bash open. Stop on any failure or unexpected identity. Port 9090 must be free.

```bash
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT || exit 1
cd "$HOME/hostbox" && test "$(pwd -P)" = "$HOME/hostbox" || exit 1
same_lab() {
  test "$(command -v hostbox-lab)" = /usr/local/bin/hostbox-lab &&
  test ! -L /usr/local/bin/hostbox-lab && test -x /usr/local/bin/hostbox-lab &&
  test -x .venv/bin/hostbox && test ! -L .venv/bin/hostbox &&
  cmp -s lab-wrapper /usr/local/bin/hostbox-lab &&
  .venv/bin/python -c '
import json, sys
from hostbox.client.client import daemon_identity
from hostbox.dirs import dirs
started = json.load(open("lab-start.json"))
url = "http://127.0.0.1:8817"
live = daemon_identity(dirs(), url)
sys.exit(0 if live and started["url"] == url and live[:2] == (url, started["pid"]) else 1)'
}
same_lab && /usr/local/bin/hostbox-lab get --host . demo --json | jq -e '.state == "running"' >/dev/null || exit 1
KEY=$(same_lab && cat ~/.hostbox/token) && test -n "$KEY" && same_lab || exit 1
metrics() { (cd "$HOME/hostbox" && same_lab) && curl -q --noproxy "*" -s -H "Authorization: Bearer $KEY" http://127.0.0.1:8817/metrics; }
```

```console
$ metrics | grep -vc '^#'
109
$ metrics | grep -E '^hostbox_(slots_held|invariant_violations.*I1")'
hostbox_slots_held 1.0
hostbox_invariant_violations{rule="I1"} 0.0
```

The count varies with activity and version. That is the whole interface: text, one number a line. Now something to collect it, and one rule for an alarm. `/metrics` answers only the owner's key, which can do everything. So this gives Prometheus a copy that only you can read, runs it as you, and is for a lab that you throw away. **Never do this with a real host's key:**

Stay in this fresh Bash. On failure, exit it to trigger cleanup. If cleanup fails or Docker returns no ID, keep the lab isolated and inspect the reported directory and container in this guest. Verify the original mount and ID before removal. If unsure, discard only the verified disposable guest using the lab page. Never print the token.

```bash
same_lab && watch_dir=$(mktemp -d /tmp/hb-watch.XXXXXXXX) || exit 1
watch_id=$(stat -c '%d:%i' "$watch_dir") && test -n "$watch_id" || exit 1
prom=
finish_watch() {
  local failed=0
  unset KEY
  if [[ $prom =~ ^[0-9a-f]{64}$ ]]; then
    sg docker "docker rm -fv $prom" || { echo "Check container $prom in this guest" >&2; failed=1; }
  else
    failed=1
    echo "No verified monitor ID. Inspect this guest." >&2
  fi
  cd "$HOME/hostbox" && test -d "$watch_dir" && test ! -L "$watch_dir" &&
  test "$(stat -c '%d:%i' "$watch_dir")" = "$watch_id" &&
  rm -f -- "$watch_dir/token" "$watch_dir/prometheus.yml" "$watch_dir/rules.yml" &&
  rmdir "$watch_dir" || { echo "Inspect private files in $watch_dir" >&2; failed=1; }
  return "$failed"
}
trap finish_watch EXIT
install -m 600 ~/.hostbox/token "$watch_dir/token" && same_lab && cd "$watch_dir" || exit 1
test -x /usr/local/bin/hostbox-lab && cat > prometheus.yml <<'Y' || exit 1
global: {scrape_interval: 2s, evaluation_interval: 2s}
rule_files: [rules.yml]
scrape_configs:
- job_name: hostbox
  authorization: {credentials_file: /etc/prometheus/token}
  static_configs: [{targets: ['127.0.0.1:8817']}]
Y
test -x /usr/local/bin/hostbox-lab && cat > rules.yml <<'Y' || exit 1
groups:
- name: hostbox
  rules:
  - alert: HostboxDown
    expr: up{job="hostbox"} == 0
    for: 10s
Y
captured=$(test -x /usr/local/bin/hostbox-lab && sg docker "docker run -d --network host --user $(id -u):$(id -g) --tmpfs /prometheus:mode=1777 -v $PWD:/etc/prometheus:ro prom/prometheus:v3.9.1 --config.file=/etc/prometheus/prometheus.yml --web.listen-address=127.0.0.1:9090") && [[ $captured =~ ^[0-9a-f]{64}$ ]] || exit 1
prom=$captured
sleep 12
ask() { curl -q --noproxy "*" -s http://127.0.0.1:9090/api/v1/query --data-urlencode "query=$1" | jq -c '.data.result[] | [.metric.outcome // .metric.alertstate // .metric.job, .value[1]]'; }
```

**Ask how many commands ran.** One of each kind first, so that both counters exist. Then 60 good ones and a bad one:

```console
$ ask up
["hostbox","1"]
$ hostbox-lab exec --host . demo -- true; hostbox-lab exec --host . demo -- false; sleep 5
$ for i in $(seq 60); do hostbox-lab exec --host . demo -- true; done; hostbox-lab exec --host . demo -- false
$ sleep 3; ask 'sum by (outcome) (increase(hostbox_execs_total[1m]))'
["ok","64.235"]
["nonzero","1.13725"]
```

**64.235 commands?** You ran 60. Prometheus sees the counter only every two seconds, so it takes the growth it saw and [stretches it](https://prometheus.io/docs/prometheus/latest/querying/functions/#increase) to a full minute. Metrics are for shapes and rates. For an exact count, ask the database.

**Ask for the p95.** This is the time from a request to the start of its program:

```console
$ ask 'histogram_quantile(0.95, sum by (le) (rate(hostbox_exec_overhead_seconds_bucket[1m])))'
[null,"0.0095"]
$ metrics | grep -E 'exec_overhead_seconds_bucket' | head -3
hostbox_exec_overhead_seconds_bucket{le="0.01"} 63.0
hostbox_exec_overhead_seconds_bucket{le="0.05"} 63.0
hostbox_exec_overhead_seconds_bucket{le="0.1"} 63.0
```

"9.5 ms", it says, and **no command was measured at 9.5 ms.** All 63 are in the first bucket, "10 ms or less". Prometheus [assumes they are spread evenly](https://prometheus.io/docs/prometheus/latest/querying/functions/#histogram_quantile) in it, and 95% of 10 is 9.5. The truth could be 2 ms. Before you trust a percentile, look at which bucket it fell into.

**Now break it**, and watch an alarm think:

```console
$ (cd "$HOME/hostbox" && same_lab && /usr/local/bin/hostbox-lab down --keep) || exit 1
hostboxd stopped.
$ sleep 4; ask up; ask ALERTS; sleep 11; ask ALERTS
["hostbox","0"]
["pending","1"]
["firing","1"]
```

First `pending`, then `firing`. The rule says `for: 10s`, so a restart of three seconds wakes nobody. And look at who noticed: not hostbox. **A dead program can't say that it is dead.** Something else has to ask.

Clean up, and start hostbox again:

```sh
trap - EXIT
finish_watch || exit 1
sg docker '/usr/local/bin/hostbox-lab up --runtime docker --detach'
```

## When to page someone about an error budget

| Alarm | Good? |
|---|---|
| CPU over 80% | No. Perhaps it is simply working |
| One request failed | No. Some always will |
| Creates fail for 5% of users, for 10 minutes | Yes. Somebody is hurt, and it goes on |
| The disk will be full in 4 hours | Yes. A person can still prevent it |

Use the *error budget* from [chapter 13](/hostbox/guide/13-measuring/#the-idea-look-at-the-shape). Say 99.9% must work over 30 days, so 0.1% may fail. If failures come 14.4 times faster than that, one hour eats 2% of the month's budget. Google's workbook uses [exactly that number](https://sre.google/workbook/alerting-on-slos/) for "wake somebody". A slower burn makes a ticket for the morning.

## Where to find metrics, logs and request IDs

```mermaid
flowchart LR
    R[a request] --> H[hostboxd]
    H --> M[/metrics:<br/>counters, histograms/]
    H --> L[journal: failures and repairs,<br/>with the request id]
    H --> E[(events and operations:<br/>what was done)]
    H --> A[the answer,<br/>with the request id]
    P[your Prometheus] -- asks --> M
```

| Question | Where hostbox answers it |
|---|---|
| Is it healthy? | `hostbox_invariant_violations`, which must be 0, and the [other metrics](/hostbox/spec/ops/#metrics) |
| Where did a create spend its time? | `hostbox_runtime_step_seconds`, one label for each step |
| What happened to machine `demo`? | Its events and operations, in the database |
| Why did *my* request fail? | The `requestId` in the error, and the same id in the journal |

**One metric is worth copying: the count of broken rules.** The reconciler checks its own promises on each tick, such as "never more slots than the limit", and reports how many are broken. It is 0 or it is a bug. No threshold to argue about.

The step times are a small, home-made trace. The metric sums them over all creates, and each operation also keeps its own list of `steps`. It is a list, not a tree across programs. With one server program that is mostly enough. With ten, it wouldn't be.

## What the logs missed and what they exposed

**The log that hid the news.** hostbox wrote a line for each request. Making, using, and deleting one machine gave about six, half of them "I asked if it is done", answered "200". The journal keeps a fixed amount, so the dull lines pushed out the ones that matter. They also cost disk writes.

| For one create, exec, delete | Before | Now |
|---|---|---|
| Journal lines from `hostboxd` | 5.85 | 0 |
| Journal bytes written to the disk | 666 KiB | 505 KiB |

Now a request that worked writes no line, except an agent's call to `/mcp`, which writes one with its token's id. One that failed writes one, with its id. At most 60 a minute for each kind, so a client in a loop can't flood it.

**The log that said too much, and too little.** At the detailed level, the log held a **live bearer token**, and tickets for screens. At the normal level, some lines that were written for the owner never came out at all, because one part of the logging was not set up. Both were found by reading the real output of a real run. A test now uses a token, a secret, and the proxy, and then searches the log for them.

**A log is a copy of your data that more people can read.** Treat it so.

## How much telemetry to collect

**Why not log everything and search it?** It works until the bill comes. And a search over text is slow at "how many, for each minute, last week", which a metric answers at once.

**Why not trace every request?** Storage again. Most systems keep a sample. The good ones decide at the *end*, so they can keep all that were slow or failed.

**Why not alarm on everything, to be safe?** People stop reading. An alarm that is ignored nine times will be ignored the tenth.

**Why does Prometheus ask, instead of being told?** If a target stops answering, that itself is news: `up` becomes 0. With pushing, silence could mean "fine". For jobs that live only seconds, asking doesn't work, and pushing does.

## Check yourself

1. When do you reach for a metric, a log, or a trace?
2. A dashboard says p99 is 4.9 s for hours, and never moves. What do you suspect?
3. Somebody adds `user_id` as a label. What happens?
4. Your alarm on CPU fires every night, and nobody was ever hurt. What do you do?
5. **A trade-off.** You can keep every trace for a day, or 1% of them for three months, for the same money. Which?

<details>
<summary>Answers</summary>

1. Metric: is it bad, how much, since when. Trace: which part of a request that crosses programs. Log: the details of one event. In practice, in that order.
2. A bucket edge. Most likely all slow requests are in one wide bucket, such as 2.5 to 5 s, and the number is only its upper end. Add buckets there, or look at raw timings.
3. A new set of series for each user. Memory grows with users until the metrics server falls. Put the id in logs and traces.
4. Delete it, or make it a line on a dashboard. Alarm on what the CPU would *cause*, such as slow answers.
5. It depends on your questions. "What happened to this customer an hour ago?" needs all of them, for a short time. "Is it slower than last quarter?" is better asked of a metric than of old traces. So a common answer is: all for a day, or keep the slow and failed ones longer, and let metrics hold the history.

</details>

**Next:** [20. Cloud basics](/hostbox/guide/20-cloud/): the same ideas, rented by the hour.
