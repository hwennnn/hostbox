# 15. Databases: the part that must not forget

Two requests both succeed in reserving the last slot. Each ran inside a transaction. What did the database guarantee, and what did the programs still need to check?

hostbox stores its state in one local SQLite file, with no separate database server or replica. You'll use PostgreSQL in the lab to watch two concurrent writers interfere with each other, then see how an index changes a query and what a second copy of the data can protect.

**Allow about 15 minutes.** You'll need chapter [3](/hostbox/guide/03-desired-and-actual/) and [the lab](/hostbox/how-to/make-a-lab/), steps 1 to 3 only. [Glossary](/hostbox/guide/glossary/)

## The problem

| | Request A | Request B |
|---|---|---|
| 1 | reads "1 free" | |
| 2 | | reads "1 free" |
| 3 | writes "0 free", takes it | |
| 4 | | writes "0 free", takes it |

Two winners, one slot. Each program is correct alone. The bug lives *between* them, in the time from the read to the write. This is a **lost update**, and it happens with coupons, seats, and bank balances every day.

## Transactions, isolation levels and indexes

**A transaction is all or nothing.** "Take the slot, write the grant, note the event" are three writes. If the power goes after the second, none of them happened. That is *atomic*.

**A commit is a promise to the disk.** "Committed" should mean "still there after a power cut". Writing the whole table each time would be slow, so databases write a short note to a log first, the **write-ahead log** (WAL), and tidy the tables later. After a crash, they replay it.

**Isolation is a dial, not a switch.** It says how much of others' work you may see half way through:

| Level | What it means | What it costs |
|---|---|---|
| Read committed (PostgreSQL's default) | Each *statement* sees what is committed now | The lost update above can happen |
| Repeatable read | The whole transaction sees one snapshot | You may be refused, and must retry |
| Serializable | As if all ran one at a time | The same, more often |

**An index is a second copy, sorted another way.** To find "the last five events of machine 42", a table in time order is the wrong book. An index is the right one, kept up to date at every write.

## Try it: lose ninety updates

**Inside the lab**, become root, so that Docker answers without fuss:

```sh
sudo -i
```

In that root shell, confirm Docker uses the disposable guest’s local engine. Keep this shell open. Stop if setup fails. The database needs a few seconds to accept TCP connections.

Use a fresh root Bash. If setup fails, the exit handler attempts cleanup by the full ID. If it reports a failure or Docker never returned an ID, stop and inspect the guest’s inventory. Never remove a container by a guessed name. If ownership is uncertain, use the lab’s verified disposal procedure.

```bash
work=$(mktemp -d) && cd "$work" || exit 1
pg=
finish_pg() {
  if [[ $pg =~ ^[0-9a-f]{64}$ ]]; then
    docker rm -fv "$pg" || { echo "Check container $pg in this guest" >&2; return 1; }
    pg=
  else
    echo "No verified container ID. Inspect this guest." >&2
    return 1
  fi
  test "$PWD" = "$work" && test . -ef "$work" && rm -f -- take.sql && cd / && rmdir "$work"
}
trap 'finish_pg || echo "Inspect $work before leaving the lab" >&2' EXIT
captured=$(docker run -d -e POSTGRES_PASSWORD=lab postgres:18-alpine) && [[ $captured =~ ^[0-9a-f]{64}$ ]] || exit 1
pg=$captured
for i in $(seq 30); do
  docker exec "$pg" pg_isready -q -h 127.0.0.1 -U postgres && break
  sleep 1
done
docker exec "$pg" pg_isready -h 127.0.0.1 -U postgres || exit 1
sql() { docker exec "$pg" psql -U postgres -q "$@"; }
sql_stream() { docker exec -i "$pg" psql -U postgres -q "$@"; }
bench() { docker cp -q take.sql "$pg":/tmp/ && docker exec -e PGDATABASE=postgres "$pg" pgbench -U postgres -n -f /tmp/take.sql -c 10 -t 10 "$@" 2>&1 | grep -E 'actually|failed'; }
```

`bench` runs a file as 10 clients at once, 10 times each: 100 takes from a pool of 100.

```console
$ sql -c "create table pool (id int primary key, free int); insert into pool values (1, 100)"
$ cat > take.sql <<'S'
begin;
select free from pool where id = 1 \gset
update pool set free = :free - 1 where id = 1;
commit;
S
$ bench
number of transactions actually processed: 100/100
number of failed transactions: 0 (0.000%)
$ sql -tc "select free from pool"
   90
```

(If the first command says it can't connect, wait a few seconds: the server is still starting. `\gset` puts the answer into the variable `:free`.)

Here 100 were taken and 90 are left. The exact count and the number of retries below depend on timing. **Ninety updates vanished, inside transactions, with no error.** Now fix it two ways.

**Lock first.** `for update` means "I will change this row, so everybody else wait":

```console
$ sql -c "update pool set free = 100"
$ sed -i 's/ .gset/ for update \\gset/' take.sql; bench; sql -tc "select free from pool"
number of transactions actually processed: 100/100
number of failed transactions: 0 (0.000%)
    0
```

**Or be strict, and retry.** No lock, but the serializable level:

```console
$ sql -c "update pool set free = 100"
$ sed -i 's/ for update//; s/^begin;/begin isolation level serializable;/' take.sql; bench; sql -tc "select free from pool"
number of transactions actually processed: 13/100
number of failed transactions: 87 (87.000%)
   87
$ sql -c "update pool set free = 100"
$ bench --max-tries=100; sql -tc "select free from pool"
number of transactions actually processed: 100/100
number of failed transactions: 0 (0.000%)
    0
```

In the first run 87 were refused, and the pool is still right: 13 taken, 87 left. Nothing was lost, because nothing was accepted wrongly. PostgreSQL's docs say it plainly: a program that uses this level [must be ready to retry](https://www.postgresql.org/docs/current/transaction-iso.html).

The level below, repeatable read, also refuses this one, because both change the *same* row. Serializable also catches conflicts between *different* rows, such as two doctors who each go off duty because the other is still on.

When all you need is a number that goes down, don't read it at all: `update pool set free = free - 1 where id = 1 and free > 0` does it in one statement.

## Try it: the right book

Half a million events from 5,000 machines. Who did what, last?

```console
$ sql -c "create table events (id bigserial primary key, machine int, note text)"
$ sql -c "insert into events (machine, note) select i % 5000, 'x' from generate_series(1, 500000) i; analyze events"
$ explain() { sql -tc "explain (analyze, costs off, timing off, buffers off, summary off) select * from events where machine = 42 order by id desc limit 5"; }
$ explain
 Limit (actual rows=5.00 loops=1)
   ->  Index Scan Backward using events_pkey on events (actual rows=5.00 loops=1)
         Filter: (machine = 42)
         Rows Removed by Filter: 24954
         Index Searches: 1
$ sql -c "create index on events (machine, id)"
$ explain
 Limit (actual rows=5.00 loops=1)
   ->  Index Scan Backward using events_machine_id_idx on events (actual rows=5.00 loops=1)
         Index Cond: (machine = 42)
         Index Searches: 1
```

It read 24,959 rows to give you 5. With an index on `(machine, id)`, it goes to machine 42 and reads five in a row. The order of the two columns matters: `(id, machine)` would be the first book again.

**It isn't free:**

```console
$ sql -tc "select pg_size_pretty(pg_table_size('events')), pg_size_pretty(pg_indexes_size('events'))"
 21 MB          | 26 MB
```

The indexes are now bigger than the data, and every insert has to write them all.

## Try it: a queue in a table

Several workers want the next job, and no two may get the same. One takes a job and holds it for three seconds, while another asks:

```console
$ sql -c "create table jobs as select i as id, 'queued' as state from generate_series(1, 4) i"
$ (echo "begin; select id from jobs where state = 'queued' order by id limit 1 for update skip locked;"; sleep 3; echo "commit;") | sql_stream -t &
$ sleep 1; sql -tc "select id from jobs where state = 'queued' order by id limit 1 for update skip locked"; wait
  1

  2
```

The second didn't wait and didn't get job 1. [`skip locked`](https://www.postgresql.org/docs/current/sql-select.html) steps over a row that somebody holds. If a worker dies, its transaction ends, and the job is free again. Many teams need no other queue than this.

This demo leaves out one step: a real worker writes `state = 'done'` before it commits, or the job is still `queued` and comes round again. The cost is a transaction that stays open as long as the job, so long jobs need another way, such as a lease.

Only the piped transaction uses `sql_stream`, which reads stdin. Clean up the container by its returned ID and leave the root shell. If setup failed or the ID was lost, inspect the disposable lab before cleanup.

```sh
trap - EXIT
finish_pg && exit
```

## How SQLite protects the last slot

```mermaid
flowchart LR
    A[request] --> W
    B[converger] --> W
    C[reconciler] --> W[one lock, one writer:<br/>BEGIN IMMEDIATE]
    W --> L[(WAL)]
    L --> S[sync to disk]
    S --> OK[only now: the answer]
    R[lists, dashboard] --> RO[a read-only<br/>connection] --> L
```

**Two requests can't both take the last slot, because there is one writer.** Every change takes one lock and opens with [`BEGIN IMMEDIATE`](https://www.sqlite.org/lang_transaction.html), which claims the right to write *before* the first read. The gap between reading and writing is still there. Nobody else can be in it. The grant, the slot's row, and its event are one transaction ([the store](https://github.com/hwennnn/hostbox/blob/main/hostbox/store/store.py)).

**Rules live in the database too.** A unique index allows one live machine per name, and another allows one active operation per machine ([the schema](https://github.com/hwennnn/hostbox/blob/main/hostbox/store/schema.sql)). If the code has a bug, the write fails. That is better than a second truth.

**An answer waits for the disk.** SQLite's setting here (`synchronous = NORMAL`) may lose the last commits in a power cut. So hostbox syncs the log itself, once for many commits that arrive together, and tells you "yes" only after that.

SQLite's own page says [when that is the right choice](https://www.sqlite.org/whentouse.html): data on the same computer as the program, and few writers at once. A server database starts to pay when programs on *different* computers write to the same data.

## Slow commits and a growing table

**The disk that stopped everything.** hostbox's server runs many requests on one thread, in turns. The database was called on that thread. That is fine while a write is quick. On a busy disk some were not, and then *every* request stood still, even "are you alive?".

Moving the writes to another thread was the plain part. A stall remained, and it was in **reads**. By default Linux notes when a file was last read, and that note can wait for the disk's own log.

| On a busy disk, 12 runs a side | Before the last fix | Now |
|---|---|---|
| Slowest "are you alive?", median run | 41 ms | 16 ms |
| The same, worst run | 1,409 ms | 34 ms |

**A list that got slower with age.** A page of machines looked through the deleted ones too. It took 149 SQLite steps with 10 of them in the database, and 12,089 with 2,000. The page shown was the same. With the right index and question it is 106 steps, whatever the history. Ask of each list: does its cost grow with what I *show*, or with what I ever *stored*?

## Copies: what a second one gives you

A **replica** is another server that replays the first one's log. It can answer reads, and it can take over.

| You might expect | What you get |
|---|---|
| No data lost when the first one dies | By default PostgreSQL's copy is [a little behind](https://www.postgresql.org/docs/current/warm-standby.html#STREAMING-REPLICATION). The last commits can be lost |
| "Then make it wait for the copy" | You can (*synchronous* replication). Each commit then costs a network trip, and stops if the copy is gone |
| Read what I just wrote | Not from a copy that is behind |
| A backup | No. A wrong `delete` is copied in a moment. A backup is a copy *from before* |

When one server can't hold the writes, you split the rows over several by some key. That is **sharding**. Each question that crosses two shards gets hard, so it comes last, after better indexes, a bigger server, and replicas for reads.

## When stricter isolation and more indexes help

**Why not serializable everywhere?** It is a good default if every caller can retry. Many can't: they already sent the e-mail.

**Why not an index on every column?** Each one is paid for at every write, in memory, and on disk. Add one for a question you really ask.

**Why not a cache in front, when it is slow?** A cache is a second truth that can be old. First look at the question with `explain`. Going from 24,959 rows to 5 beats any cache.

**Why not a NoSQL database, "because it scales"?** You give up something by name, often joins or transactions across rows, and get easy splitting. Do it when you can say which one you give up, and why you need the splitting.

## Check yourself

1. Two requests take the last seat inside transactions, and both succeed. How, and what are two fixes?
2. What does "committed" promise, and what can break that promise?
3. Why does an index on `(machine, id)` help "the last five of one machine", and one on `(id, machine)` not?
4. You read your own write from a replica, and it isn't there. What happened, and what do you do?
5. **A trade-off.** A service on one server uses SQLite and works well. Somebody wants to move it to PostgreSQL "for production". What do you ask, and when do you agree?

<details>
<summary>Answers</summary>

1. At read committed, both read the row before either wrote it. Lock it with `for update`, or use one statement that checks and changes, or use repeatable read or stricter, and retry. A unique constraint on the seat also stops the second.
2. That the change survives a crash. A disk that says "synced" too early breaks it, and so does a setting that skips the sync, or a failover to a copy that was behind.
3. An index is sorted by its first column. The first one keeps all of machine 42 together, newest at one end. The second is in time order, so machine 42 is scattered.
4. The copy was behind. Send that user's reads to the main server for a while, or wait until the copy has reached the position of your write.
5. Ask how many programs write, from how many computers, and what must survive the loss of this one. SQLite has nothing to run, no network trip, and a backup is one file, made with [its backup command](https://www.sqlite.org/backup.html). PostgreSQL gives many writers, a standby, and access over a network, and it needs somebody to run it. Agree when a second server must write, or when losing this server must not mean restoring from a backup.

</details>

**Next:** [16. Services that fail well](/hostbox/guide/16-services/): the program in front of the database, and the callers that never wait politely.
