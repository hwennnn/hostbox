# 16. Services that fail well

The disk slows down for ten seconds, then recovers. A minute later the server is still falling behind. Why would clients that retry failed requests make the outage last longer?

hostbox runs a single server with no load balancer, message broker or standby server. Even here, the caller's timeout and the server's queue limit affect each other. You'll see how retries build up, then look at how an API can tell clients when to try again.

**Allow about 15 minutes.** You'll need chapters [12](/hostbox/guide/12-the-api/) and [15](/hostbox/guide/15-databases/), a fresh Bash with the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it), `curl` and `jq`. No Linux lab required. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## How retries prolong an outage

A service answers 100 requests a second. For ten seconds the disk is slow, and it answers 50. Watch what a normal set of clients does next:

1. Requests wait. Some pass their client's time limit.
2. Those clients try again. Now 150 requests a second arrive.
3. The server works on the first try too, though nobody waits for that answer any more.
4. The disk recovers. The load doesn't.

The small fault is gone, and the service is still down. Its own callers keep it down. Google's SRE book calls this [a cascading failure](https://sre.google/sre-book/addressing-cascading-failures/).

It also multiplies. If five layers call each other and each tries three times, one click at the top can become 3 × 3 × 3 × 3 × 3 = **243** calls at the bottom ([AWS's example](https://aws.amazon.com/builders-library/timeouts-retries-and-backoff-with-jitter/)).

## Deadlines, retry limits and backpressure

| Rule | Because |
|---|---|
| **Set a deadline** on every call | Without one, a stuck server makes a stuck client |
| **Retry only what is safe to repeat** | `GET` is. "Pay" is not, unless it carries [an idempotency key](/hostbox/guide/12-the-api/#the-idea) |
| **Retry only what can change** | "No such machine" is the same in a second. "Too busy" may not be |
| **Wait longer each time, and at random** | The next exercise |
| **Retry at one layer**, with a budget | Or you get the 243 |
| **Bound each queue**, and refuse past it | A line longer than people's patience is work for nobody |
| **Give each kind of work its own room** | So one kind can't use up everything (a *bulkhead*, as in a ship) |

## Try it: a thousand polite clients

A server answers 100 calls a second. A thousand clients ask at the same moment, and every one refused tries again. Save as `retry.py` in the directory printed by the chapter 1 setup:

```python
import random
random.seed(1)

def run(wait):
    due = [(0.0, 0)] * 1000                 # 1,000 clients ask at the same moment
    sent = done = tick = 0
    while due:
        now = tick / 10                     # the server can answer 10 calls in each 0.1 s
        calls = [c for c in due if c[0] <= now]
        due = [c for c in due if c[0] > now]
        random.shuffle(calls)
        sent, done = sent + len(calls), done + len(calls[:10])
        due += [(now + wait(tries), tries + 1) for _, tries in calls[10:]]
        tick += 1
    return sent, now

for name, wait in [
    ("again after 0.1 s", lambda n: 0.1),
    ("1, 2, 4 ... 16 s", lambda n: min(16, 2**n)),
    ("random, up to 1, 2, 4 ... 16 s", lambda n: random.uniform(0, min(16, 2**n))),
]:
    sent, took = run(wait)
    print(f"{name:32}{sent:6} calls for 1000 answers, all done after {took:5.1f} s")
```

```console
$ python3 "$LAB_DIR/retry.py"
again after 0.1 s                50500 calls for 1000 answers, all done after  10.8 s
1, 2, 4 ... 16 s                 50500 calls for 1000 answers, all done after 1535.0 s
random, up to 1, 2, 4 ... 16 s    4216 calls for 1000 answers, all done after  21.5 s
```

**Waiting longer didn't help by itself.** In the second line all the clients still come back *together*, ten get in, and the rest wait, soon 16 seconds each time, for the next crush. The server sits idle in between. Random waits, called **jitter**, spread them out: twelve times fewer calls.

The first line finishes soonest, and that is a trap in the model. Here a refusal costs the server nothing. Real refusals cost something, and 50,000 of them can be the thing that keeps it down.

## Try it: turn the page while the book changes

Lists come in pages. The obvious way is "page 2, please", meaning "skip two, give me the next two". Use the fake runtime and keep the last ID for the deletion below. Stop if any create fails.

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ for n in a b c; do hostbox-lab create --host . --name "$n" --mem-mib 256 || break; done
a running
b running
c running
$ d_id=$(reply=$(hostbox-lab create --name d --mem-mib 256 --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))')
$ KEY="Authorization: Bearer $(cat "$LAB_DIR/token")"
$ page() { curl -q --noproxy "*" -s -H "$KEY" "$LAB/v1/machines?limit=2$1" | jq -c '{names: [.machines[].name], nextCursor}'; }
$ page
{"names":["d","c"],"nextCursor":"3"}
```

Before you ask for the next page, somebody deletes `d`:

```console
$ test -n "${d_id:-}" && hostbox-lab rm --host . "$d_id" --yes
d deleted
$ page "&cursor=3"
{"names":["b","a"],"nextCursor":null}
```

Right: `b`, then `a`. "Skip two" would now skip `c` and `b`, and you would never see `b`. The **cursor** says "after number 3", and that stays true whatever happens before it. It can also be cheap: with an index in the list's order, a database goes straight there ([chapter 15](/hostbox/guide/15-databases/#try-it-the-right-book)).

## Try it: a refusal you can act on

```console
$ curl -q --noproxy "*" -si -H "$KEY" "$LAB"/v1/machines/nope | grep -iE '^HTTP|x-request-id|error'
HTTP/1.1 404 Not Found
x-request-id: req_01mah5pg1myvadxbbms3j86dqm
{"error":{"code":"not_found","message":"no machine nope","requestId":"req_01mah5pg1myvadxbbms3j86dqm","retryable":false,"retryAfterSeconds":null,"operationId":null}}
```

| Part | Who it is for |
|---|---|
| `404` | Every HTTP tool in the world |
| `code` | A program. It never changes, so code may branch on it |
| `message` | A person. The words may get better |
| `retryable` | The retry loop. No guessing from the status |
| `requestId` | You, tomorrow, looking for it in the log |

There is a standard shape for this, [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457.html). hostbox uses one of its own. What matters is that there is *one*, for every error.

Stop the lab: `lab-finish`.

## Queues, revisions and API compatibility

```mermaid
flowchart LR
    C[a request] --> K{token over<br/>its rate?}
    K -- yes --> R[429, and when<br/>to come back]
    K -- no --> Q{the line for a<br/>slot is full?}
    Q -- yes --> R
    Q -- no --> D[write it down,<br/>answer 202]
    D --> L[wait in a line<br/>you can see]
    L --> G[run, when a<br/>slot is free]
```

**A thousand creates are a thousand rows.** With four slots, four run and the rest wait, each knowing its place. The line is in the database, so a restart doesn't lose it. The oldest is never passed by a younger one of the same priority, or a big machine would wait for ever behind small ones. Nothing that runs is thrown out to make room ([the rules](/hostbox/spec/ops/#1000-agents-and-4-slots)).

**The client retries carefully.** It repeats only a `GET` or a request with a key, only when the server says `retryable`, for as long as the server asks or for a random and growing time, and only within a total budget ([the client](https://github.com/hwennnn/hostbox/blob/main/hostbox/client/client.py)).

**Two editors can't overwrite each other.** A machine has a *revision* number. Send `If-Match: 1` when it is at 5, and the change is refused. The answer names both numbers, and says to read the machine and send again. It is [chapter 15's lost update](/hostbox/guide/15-databases/#the-problem), one floor higher, where no database lock can reach, because a person is thinking in the middle.

**An API can grow, not shrink.** Adding a field to an answer is safe if clients ignore what they don't know. Removing one, renaming one, or making an optional input required breaks somebody. Google's rules list [which change is which](https://google.aip.dev/180).

## Nine failed retries and 40 blocked threads

**Nine tries at a sure failure.** A sleeping machine's saved memory could not be loaded. Firecracker said so at once. hostbox tried again, nine times over two minutes, and built a fresh jail for each. Its own error at the end said `retryable: false`.

| | Before | Now |
|---|---|---|
| Firecracker refuses the image (a `4xx`) | 9 tries, 121.5 s | 1 try, and the answer says what to do |
| No answer, or a `5xx` | Tried again | The same |

"You are wrong" and "I am unwell" need different replies. That is what `4xx` and `5xx` are for.

**The waiting room that filled the shop.** An agent can wait for a person to hand a screen back. It may take many minutes. Each such wait held one of the 40 threads that serve all agent tools. So 40 waits, from five clients within their limits, blocked *every* tool for everybody. Now waits have threads of their own, at most 32 on a host may wait, and the next one is told `429`. Slow work and quick work should never share a room.

## Choosing timeouts and queue limits

**Why not a longer timeout, so that fewer calls fail?** Then a stuck server holds more callers for longer. Set it a little above the slow end of normal, such as the p99.9.

**Why not a queue without a limit? Then nobody is refused.** They are, only later. If a caller gives up after 10 seconds, work that waits 60 is done for nobody.

**Why not split it into small services from the start?** Each split turns a function call into a network call, which can be slow, fail, or happen twice. Split when two parts need different teams, scale, or safety. hostbox has one such split, the egress proxy, because it handles hostile traffic.

**Why not exactly-once delivery?** Over a network, you can't have it: a lost answer looks like a lost request. What you can have is at-least-once delivery plus a receiver that ignores repeats. Together they look like once.

## Check yourself

1. A service recovered its database an hour ago, and it is still failing. What might be going on, and what do you do now?
2. Which requests may a client repeat without asking?
3. Why does a cursor beat a page number?
4. What is the difference between a rate limit, a queue limit, and a circuit breaker?
5. **A trade-off.** An endpoint takes 30 seconds of work. Do you make the caller wait, or answer `202` and let them ask later?

<details>
<summary>Answers</summary>

1. Retries keep it over its limit. Cut the load: refuse most requests at the door, let it catch up, and let traffic back in steps. Then add jitter, retry budgets, and a bounded queue, so that it can't happen the same way.
2. Those that are safe or idempotent: `GET`, `PUT`, and `DELETE` by [HTTP's own rules](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2). A `POST` only with an idempotency key that the server honours.
3. It doesn't skip or repeat rows when the list changes, and it doesn't get slower with depth. The price: no jump to page 57.
4. A rate limit is about one caller and protects the others. A queue limit is about the server and protects it from work it can't finish in time. A circuit breaker sits in the *caller*: after many failures it stops calling for a while.
5. Waiting is simple, and one connection holds the answer. But proxies often cut a quiet connection, a retry repeats the work, and a restart loses it. `202` with an operation to watch survives all three, and costs a table, a second route, and harder clients. For seconds, wait. For minutes, or for work that costs money, write it down first. You can also offer both: hostbox answers `202`, and lets the caller wait on the operation.

</details>

**Next:** [17. Streaming](/hostbox/guide/17-streaming/): answers that never end, and what to do when the newest matters more than all of them.
