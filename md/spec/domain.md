# Domain

This page defines the words hostbox uses, the records it keeps, and the rules that must always hold. Every rule has a number and a test. The API, the code, and the other spec pages use these words with these meanings and no others.

## Vocabulary

| Word | Meaning |
|---|---|
| machine | The durable thing an agent owns. A machine is an identity, a disk, and settings. A machine exists whether or not anything is running. |
| disk | The machine's durable bytes, mounted at `/data` in the guest. The disk is the only part of a machine that survives a stop. |
| instance | One run of a machine on a host: a container or a microVM. An instance is disposable. Each start makes a new instance with a new id. |
| slot | A reservation of host capacity for one instance. A slot is a row in the database, not a process. |
| host | The computer that runs `hostboxd` and its instances. One `hostboxd` manages one host. |
| runtime | The code that makes instances and disks on a host. `docker`, `firecracker`, and `fake` are runtimes. |
| memory image | A file that holds a suspended instance's memory. Only a runtime with the `suspend` capability makes one. |
| template | A named, versioned image that a new instance boots from. The template is the root filesystem. A listed version carries `id`, `version`, `digest`, `desktop`, `min_mem_mib`, `egress_hosts`, `vcpus`, and `bytes`, what it takes on the host or `None` where the runtime cannot say. |
| snapshot | An immutable copy of one machine's disk, with the template it was used with. |
| operation | One requested change to one machine. It ends `succeeded` or `failed`. |
| exec | One command run inside a running machine. |
| pool | All slots of a host, plus the queue of operations that wait for a slot. |
| reaper | The loop that stops or deletes machines by policy: idle time, maximum runtime, delete deadline. |
| reconciler | The loop that compares the database with the runtime and repairs the difference. |
| converger | The worker that carries one operation forward, one step at a time. |
| desktop | The graphical session of a machine: an X display, a window manager, and a browser. |
| control | The right to send keyboard and pointer input to a desktop. Either `agent` or `human` holds it. |

`state` always means lifecycle state. The durable bytes are the disk, never "state".

## What survives what

| Event | Disk (`/data`) | Root filesystem | Memory and processes | Slot |
|---|---|---|---|---|
| stop, then start | kept | reset to the template | lost | released, then acquired again |
| suspend, then resume | kept | kept | kept | released, then acquired again |
| instance dies (OOM, crash) | kept | lost | lost | released by the reconciler |
| host reboot | kept | lost, except for suspended machines | lost, except for suspended machines | released by the reconciler |
| delete | deleted | deleted | lost | released |
| `hostboxd` crash | kept | kept | kept | kept |

The root filesystem is read-only and comes from the template on every start. System packages installed with `apt` do not survive a stop. Tools installed under the home directory do, because `HOME` is `/data/home`. This rule is the same on every runtime. [D2](/hostbox/spec/decisions/) says why.

## Records

The database is one SQLite file in WAL mode: `~/.hostbox/hostbox.sqlite3` with `hostbox up`, and `/var/lib/hostbox/hostbox.sqlite3` on a Linux install. Only the `hostbox.store` module runs SQL.

A transaction that only reads runs on the event loop, on a read-only connection of its own: it takes no lock, sees every commit that ended before it began, and waits for no writer. Every write while hostboxd serves, a request's, the token bookkeeping, exec records, a file transfer's activity, and the converger's, the reconciler's, and the reaper's, runs as one transaction on the store's one writer thread, in the order they were asked for, so a write the disk holds up holds up only what waits for it: `/healthz` and a read still answer. A write once asked for commits or fails whether or not anyone still waits for it, and what must follow its commit in memory, a kick of the converger or a stop, runs on the event loop once it commits, before its asker resumes, so a cancelled request never leaves an operation committed and not driven. Nothing waits for the token bookkeeping. A replayed `Idempotency-Key` kicks every active operation, as a start does. A converger task that parks reads, with no await before it ends, that its operation is still the active one, so an operation that replaced it while it awaited a commit is driven. The event loop never takes the write lock, never commits, and never syncs, which `tests/api/test_slow_disk.py` and `tests/store/test_loop_never_syncs.py` hold. A file transfer's activity is not awaited, and it commits after every write asked for before it, so a stop the reaper decided on an older read finds the row moved on.

A commit waits for the disk only when it restarts the WAL. Every connection runs `synchronous=NORMAL` and leaves checkpoints to one thread of `hostboxd`'s own, which syncs the WAL when a commit must be durable and runs SQLite's PASSIVE checkpoint, which holds up no commit, after every 256 commits that wrote (a guess). SQLite appends the WAL in commit order and reads it back up to its first torn frame, so one sync keeps every commit before it, and a power loss keeps a prefix of the commits. The first commit that finds the WAL wholly backfilled restarts it from its start and syncs its new header, on the thread that commits; the first such sync on each connection also syncs the folder. A commit made while a checkpoint runs leaves frames that checkpoint did not backfill, so under steady writes the WAL can go many checkpoints without a restart. Once it holds more than 16384 frames since it last restarted, 64 MiB of 4 KiB pages, that thread checkpoints again under the store's lock, which holds up every transaction until that checkpoint's two syncs end, and the next commit restarts the WAL. The WAL file keeps the largest size it reached. [Performance](/hostbox/spec/performance/#what-gets-there) gives what each of these costs. Three things wait for a sync:

- An answer that reports a change goes out only once the commit that made it is on the disk: a machine, an operation, a token, a secret, a pairing, an `Idempotency-Key`, a lease. That holds when another request made the change: a replayed `Idempotency-Key` and a release of a lease already gone wait for every commit before them. A read reports no change, and an answer that only reads, `GET /healthz` or any `GET`, waits for no sync, so it can show a commit whose own answer has not gone out yet. Noting when a token was last used is bookkeeping that no answer reports, so it makes no request wait. The wait comes before the last check of the request's token, so a token that ended while its answer waited for the disk gets `401`.
- The converger, before a runtime call that removes something: a disk, a memory image, or the image a resume spends.
- The reconciler, before it removes a snapshot in `deleting`, and `POST /v1/admin/gc` before it removes an orphan. Nothing is removed on the strength of a commit that a power loss could undo.

Ending an instance waits for no sync, because a power loss ends every instance. The rest, a phase, a slot, `running`, `stopped`, a repair by the reconciler, an event, an exec record, reaches the disk with the next sync or checkpoint. A power loss that takes some of it leaves the database as a crash before it would, with every instance gone, and [crash recovery](/hostbox/spec/ops/#crash-recovery) carries on from there.

### `machines`

| Column | Type | Notes |
|---|---|---|
| `id` | text, unique | `m_` and 26 characters of lowercase Crockford base32 (a ULID) |
| `name` | text, unique among machines that are not `deleted` | 1 to 63 of `a-z`, `0-9`, `-`. Starts with a letter or digit. Default `m-` and 8 hex digits |
| `state` | text | One of the 11 states below |
| `desired_state` | text | `running`, `suspended`, `stopped`, or `deleted` |
| `revision` | integer | Starts at 1. Every write to the row adds 1 |
| `template_id`, `template_version`, `template_digest` | text | Fixed at create |
| `vcpus`, `mem_mib`, `disk_gib` | integer | Fixed at create in v1 |
| `priority` | text | `interactive` or `batch` |
| `idle_action` | text | `stop`, `suspend`, or `none` |
| `idle_after_seconds` | integer | 60 to 86400 |
| `max_run_minutes` | integer | -1 for unlimited, or 1 to 10080 |
| `start_on_boot` | integer | 0 or 1, default 0. With 1 the reconciler starts the machine again when a host reboot or an engine restart ends its run ([ops](/hostbox/spec/ops/#crash-recovery)). The migration to schema 4 adds it as 0 to every row |
| `delete_at` | text or null | RFC 3339 UTC |
| `egress_mode` | text | `none` or `allowlist` |
| `egress_hosts` | text | JSON array of hostnames |
| `secrets` | text | JSON array of secret names |
| `metadata` | text | JSON object, at most 32 keys |
| `env` | text | JSON object of names to values. Fixed at create. Validated as [the create body](/hostbox/spec/api/#machines) says |
| `snapshot_id` | text or null | The snapshot the disk was made from |
| `instance_id` | text or null | The current instance. Set and cleared with the slot row |
| `last_activity_at` | text | Updated by exec, file calls, desktop use, and leases |
| `auto_stopped_at` | text or null | Set when the reaper stopped or suspended it |
| `run_started_at`, `ready_at` | text or null | |
| `last_error_code`, `last_error_message`, `last_error_at` | text or null | Why it last left `running` without being asked |
| `created_at`, `updated_at` | text | |
| `token_id` | text or null | The agent token that created it. Null when the owner did |

The table's primary key is one more column, `seq`, an integer `AUTOINCREMENT` that orders rows by when they were made and is in no record. A tombstone whose `seq` is at or below the highest one a read saw was there at that read. It is `AUTOINCREMENT` rather than a plain rowid because SQLite gives a plain rowid back once the newest rows are deleted, and the purge deletes them; `AUTOINCREMENT` costs one write to `sqlite_sequence` per create. The migration to schema 3 rebuilds the table to add it, and keeps every row, with its rowid as its `seq`.

A partial unique index on `name` where `state` is not `deleted` keeps live names unique. Plain indexes on `name` and on `state` serve a lookup by name, tombstones included, and the reads by state. A read that every create, tick, or pass makes never loads every tombstone, so its cost does not grow with the machines deleted in the last 7 days.

### `operations`

| Column | Type | Notes |
|---|---|---|
| `id` | text, primary key | `op_` and 26 characters |
| `machine_id` | text | |
| `type` | text | `create`, `start`, `stop`, `suspend`, `resume`, `delete`, `snapshot`, `update_egress` |
| `state` | text | `queued`, `running`, `succeeded`, `failed` |
| `phase` | text or null | `making_disk`, `waiting_for_slot`, `launching`, `waiting_ready`, `saving_memory`, `destroying`, `removing_disk`, `copying_disk` |
| `trigger` | text | `api`, `idle`, `max_run`, `delete_at`, `reconciler`, `shutdown` |
| `priority` | text | Copied from the machine when the operation is made |
| `enqueued_at` | text | Queue order within a priority |
| `grace_seconds` | integer or null | For `stop`: how long process 1 gets to exit. Null for other types |
| `error_code`, `error_message` | text or null | |
| `created_at`, `updated_at` | text | |
| `token_id` | text or null | The agent token that asked for it. Null when the owner did, or when hostboxd did. Not on the wire |
| `steps` | text | JSON list of the runtime's steps for it, `[]` at first, the first and last 10 calls as [api](/hostbox/spec/api/#operation) says. Only the converger's append writes it, so a write of a stale copy of the row keeps it |

The table has one more column, `maker`, text or null, which is in no record and not on the wire: the `token_id` of the operation's machine, copied in the insert, which follows the machine's in the same transaction, and null on a machine the owner made. A machine's `token_id` never changes after its create, so the copy stays true. The migration to schema 8 adds it, read from each operation's machine, and null where that machine is gone.

A partial unique index on `machine_id` where `state` is `queued` or `running` allows one active operation per machine, and serves the listing of either state across machines, whatever the length of the history. An index on `machine_id` and `created_at` finds a machine's latest operation, and `operations_last_run`, on `machine_id`, `created_at`, and `id` where `type` is `create`, `start`, or `resume`, finds its latest run. `operations_of_maker`, on `maker` where it is not null, holds a token's operations in rowid order, the order of the listing. An ended operation is kept 7 days, and past that only while it is one of its machine's newest 100 or its latest run, as [retention](/hostbox/spec/ops/#retention-of-operations) says.

### `slots`

| Column | Type | Notes |
|---|---|---|
| `machine_id` | text, primary key | One slot per machine at most |
| `instance_id` | text, unique | `i_` and 26 characters. Chosen before the instance exists |
| `vcpus`, `mem_mib` | integer | What the slot reserves |
| `acquired_at` | text | |

### Other tables

- `snapshots`: `id` (`sn_` and 26 characters), `name`, `machine_id`, `template_id`, `template_version`, `disk_gib`, `size_bytes`, `state` (`saving`, `ready`, `deleting`), `created_at`, `token_id`.
- `tokens`: `id` (`tok_` and 26 characters), `name`, `scope` (`own`, `machine`, `all`, `owner`), `machine_id`, `max_machines`, `sha256` (of the value, which is not kept), `created`, `expires`, `last_used`, `revoked`, `made_by` (the id of the token of scope `owner` that made it, or null; the migration to schema 5 adds it as null to every row). A unique index on `sha256` finds a token by its value, and an index on `made_by`, where it is not null, finds what a token made. A token that ended more than 7 days ago goes once nothing kept names it, as [retention](/hostbox/spec/ops/#retention-of-tokens) says.
- `secrets`: `name`, `value`, `delivery` (`proxy`), `hosts` (JSON array), `header`, `format`, `version` (starts at 1, and each PUT adds 1), `updated`. No route returns the value.
- `idempotency`: `key` (the caller, as `owner` or a token id, or `batch` for a [run](/hostbox/spec/api/#runs)'s own calls, then a slash and the header's value), `fingerprint` (SHA-256 of method, path, and body), `status`, `response`, `created_at`. Rows are kept 7 days, then removed by [the purge](/hostbox/spec/ops/#the-purge).
- `leases`: `machine_id`, `lease_id`, `expires_at`.
- `execs`: `id` (`ex_` and 26 characters), `machine_id`, `command` (cut at 4096 bytes), `exit_code`, `timed_out`, `duration_ms`, `started_at`. The newest 200 per machine are kept, and a record with no exit code stays until it has one, because a restart needs it to kill the command.
- `events`: `seq`, `at`, `kind`, `machine_id`, `operation_id`, `data` (JSON). A row is never changed, and [retention](/hostbox/spec/ops/#retention-of-events) removes the oldest. The dashboard and the event stream read it. An index on `kind` and `at` counts one kind of row since a time without reading the others.
- `audit`: `seq`, `at`, `token_id`, `token_name` and `scope` (the token's when it asked), `call` (the method and the route's path pattern, as `POST /v1/machines/{id}/exec`), `machine_id` (the machine the request named or made, or null), `status`, `code` (the error code of a refusal, or null), `command` (an exec's command line as `execs` keeps it, or null). One row is one [entry of the trail](/hostbox/spec/api/#audit). A row is never changed, and [retention](/hostbox/spec/ops/#retention-of-audit) removes the oldest. Indexes on `token_id` and `seq` and on `token_name` and `seq` find one token's rows. The migration to schema 9 makes it, empty.
- `meta`: `install_id` (a UUID made at first start), `schema_version`, `runtime` (`docker`, `firecracker`, or `fake`, the runtime that made the machines, written by `hostboxd` at a start that [the checks](/hostbox/spec/ops/#the-reconciler) let through; the migration to schema 6 adds it as null).

The table `batches` holds `id` (`bt_` and 26 characters), `token_id` (the token that sent it, or null for the owner), `body` (the request as sent), `created_at`, `cancelled_at`. The table `runs` holds `batch_id`, `idx`, `state` (`queued`, `running`, `exited`, `failed`, `cancelled`), `machine_id`, `result` (JSON), `started_at`, `ended_at`, `seq` (the run's place in the order its batch's runs ended, from 1, set by the commit that ends it), keyed by `batch_id` and `idx`, with an index on the open ones. [Runs](/hostbox/spec/api/#runs) has their meaning. The migration to schema 10 adds both, empty.

### Records that are not rows

Two records are passed between layers and stored nowhere. Both live in the domain, because the pure functions take them and the domain imports no other layer.

- `Capabilities`, in `hostbox/domain/capabilities.py`: what the host's runtime can do. The fields are in [runtime](/hostbox/spec/runtime/#the-interface-is-narrow-from-the-start). The reducer reads it to refuse a suspend.
- `Budget`, in `hostbox/domain/types.py`: `max_instances`, `mem_budget_mib`, `vcpu_budget`. It is `[pool]` from the config. Admission reads it, the store's slot insert checks it, and the host plan computes it.

## States

A machine is in exactly one of these 11 states.

| State | Kind | Meaning | Holds a slot |
|---|---|---|---|
| `creating` | transitional | The disk is being made | no |
| `starting` | transitional | Waiting for a slot, or booting a new instance | after it is granted |
| `running` | resting | An instance is up and passed its ready check | yes |
| `stopping` | transitional | The instance is being destroyed | until the instance is gone |
| `stopped` | resting | Disk only | no |
| `suspending` | transitional | Memory is being saved, then the instance is destroyed | until the instance is gone |
| `suspended` | resting | Disk and memory image | no |
| `resuming` | transitional | Waiting for a slot, or restoring from the memory image | after it is granted |
| `deleting` | transitional | Everything is being removed | until the instance is gone |
| `deleted` | resting | A tombstone row. Kept 7 days so a retried delete replays, then removed by [the purge](/hostbox/spec/ops/#the-purge) | no |
| `error` | resting | The disk is missing or could not be made. Only delete is accepted. The reconciler returns it to `stopped` when the runtime lists its disk again | no |

The transitions are in [the lifecycle model](/hostbox/spec/lifecycle/). The chart there is generated from the model, not drawn by hand.

## Invariants

Each rule below is checked in three places. The TLA+ model checks it over every interleaving of the actions it contains: requests, converger steps, the reaper, the reconciler, a `hostboxd` crash, and a host reboot. A disk or a memory image that vanishes outside hostbox is not one of those actions, so I7, I8, and I9 are proven only while nothing outside removes one. The reconciler's repairs for those two losses are tested with the reconciler and are not in the model. `tests/domain/test_model_conformance.py` checks it on the real reducer with random actions and injected crashes. `GET /v1/pool` reports a live count of violations as `invariantViolations`, which must be 0.

| # | Rule | Model name | How a test proves it |
|---|---|---|---|
| I1 | A disk is attached to at most one instance | `OneInstancePerDisk` | List runtime instances by machine label. No machine has two. The Docker runtime also names the container after the machine, so the engine refuses a second one |
| I2 | Slot rows never reserve more than the host budget | `SlotsWithinCapacity` | Sum `mem_mib` and `vcpus` over `slots`. Compare with `[pool]` in the config |
| I3 | Every instance is named by its machine's slot row | `EveryInstanceHasSlot` | Every runtime instance with this install id has a `slots` row with the same `instance_id` |
| I4 | Two machines never share an instance id | `SlotsAreDistinct` | The unique index on `slots.instance_id` |
| I5 | A machine in `stopped`, `suspended`, `error`, `deleted`, or `creating` holds no slot | `RestHoldsNoSlot` | Join `machines` and `slots` |
| I6 | A machine in a transitional state has exactly one active operation. A machine with an active lifecycle operation is in a transitional state | `OpMatchesState` | Join `machines` and `operations`. A `snapshot` operation holds a `stopped` machine and an `update_egress` a `running` one: they are the two exceptions |
| I7 | A `suspended` machine has its disk and a memory image taken from its latest run | `SuspendedIsRestorable` | Runtime lists the image. The image's `run` label equals the machine's last `run_started_at` |
| I8 | A `stopped` or `starting` machine has its disk and no memory image | `StoppedIsCold` | Runtime lists no image for it |
| I9 | A `running`, `stopping`, or `suspending` machine has its disk | `RunningHasDisk` | Runtime lists the disk |
| I10 | A `deleted` machine has no disk, no memory image, no slot, and no instance | `DeletedLeavesNothing` | Runtime lists nothing with its machine label |
| I11 | The reaper never changes a machine that changed after the reaper read it | `ReaperActsOnFreshRead` | The reaper's write names the `revision` it read. A different revision makes the write a no-op |
| I12 | A runtime without the `suspend` capability never has a memory image or a machine in `suspending`, `suspended`, or `resuming` | `NoSuspendWithoutCapability` | `POST /suspend` returns `409 unsupported_on_runtime` on the Docker runtime |
| I13 | A resume never restores memory older than the machine's latest run | `ResumeUsesFreshImage` | The runtime restores paused and removes the image before the guest runs ([runtime](/hostbox/spec/runtime/#the-rules-every-runtime-keeps) rule 8). The contract suite stops it between the steps and checks that the guest did not run |
| I14 | The slot row is committed before the instance is created. The slot row is deleted after the instance is confirmed gone | part of the model's action order | Crash-injection test at each step. See `MutantRecordLater` for what breaks without it |
| I15 | At most one runtime call is in flight per machine | not modeled | The converger has one task per machine. A test starts two operations and asserts the calls do not overlap |
| I16 | No instance publishes a host port | not modeled | Inspect every instance. `PortBindings` is empty |
| I17 | The reconciler never deletes a disk or a snapshot by itself | not modeled | A disk with no machine row is reported as an orphan. Only `hostbox admin gc` removes it. A snapshot row in `deleting` is an order and not an orphan: the reconciler finishes it |
| I18 | The reconciler acts only on runtime objects that carry this installation's `install_id` | not modeled | A container with another install id is reported as `foreign` and left alone |
| I19 | Exactly one of `agent` and `human` holds control of a desktop | not modeled | See [desktop](/hostbox/spec/desktop/) |

## Who writes what

Split ownership is the failure this design is built to avoid. Each piece of state has one writer.

| State | Only writer |
|---|---|
| `machines`, `operations`, `slots` rows | `hostbox.store`, called by API handlers (new intent), by the converger (progress), and by the reconciler (repairs) |
| Lifecycle decisions: which transition is legal | `hostbox.domain.lifecycle`, a pure function with no I/O |
| Admission decisions: who gets a slot | `hostbox.domain.admission`, a pure function |
| Instances, disks, memory images, networks | The runtime, called only by the converger and the reconciler |
| Removing rows that are past their 7 days | [The purge](/hostbox/spec/ops/#the-purge), through `hostbox.store`. Nothing else deletes a `machines` or an `idempotency` row |
| Policy stops and deletes | The reaper, which only submits operations. It never calls the runtime |
| Desktop control | `hostbox.desktop.control`, in memory |

The reaper, the API, and the dashboard's buttons all change a machine the same way: they insert an operation. There is no second path.
