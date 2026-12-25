# API

This page is the contract for the HTTP API, the CLI, and the MCP tools. Field names, states, and error codes on this page are final. An implementer adds none and renames none.

## Basics

- Base URL: `http://127.0.0.1:8817`. `hostboxd` binds to loopback only. [Hosts](/hostbox/spec/hosts/#the-connect-line) covers reaching it from another computer.
- Bodies are JSON in UTF-8. Field names are camelCase. Times are RFC 3339 in UTC.
- A body field the route does not define is refused with `400 unknown_field`. Nothing changes.
- `{id}` in a machine route is the machine's id or its name.
- Every response has an `X-Request-Id` header: `req_` and 26 characters.

### Authentication

Send the owner token as `Authorization: Bearer <token>`. The token is `hbo_` and 43 characters of URL-safe base64, made once. With `hostbox up` it is in `~/.hostbox/token`, mode 0600. On a Linux install it is in `/etc/hostbox/token`, mode 0640, for root and the `hostbox` group.

Every route needs a token except `GET /healthz`, `POST /v1/pair`, `POST /v1/session`, and the routes of [signing in at /mcp](/hostbox/spec/api/#signing-in-at-mcp). Loopback is not trusted: a sandboxed process on the host can reach loopback ports, and it cannot read `~/.hostbox`.

Every route refuses a browser, and a body that is not JSON, before it looks at the token. [Security](/hostbox/spec/security/#reaching-the-api) has the rule. The dashboard relaxes it to its own origin.

An agent client sends an agent token the same way: `hba_` and 43 characters, made by `hostbox token create`. It reaches only the routes that have an MCP tool, cut down by its scope, and a route outside its scope is `403 permission_denied`. Scope `owner` is the exception: it has no tool, and reaches the routes of `all`, the [token routes](/hostbox/spec/api/#tokens), and `PUT /v1/secrets/{name}`, and no other route. A machine or a snapshot outside its scope is `404 not_found`. [Security](/hostbox/spec/security/#agent-tokens) has the scopes and the limits, and [Tokens](/hostbox/spec/api/#tokens) has the routes. A token in a query string is `400 bad_request`.

The dashboard signs in with a pairing code, or with the owner token, once, at [`POST /v1/session`](/hostbox/spec/api/#the-dashboard-session), and gets an HttpOnly, SameSite=Strict cookie named `hostbox_session_<id>`, whose `<id>` is this install's, as [the dashboard session](/hostbox/spec/api/#the-dashboard-session) says. A request that uses the cookie and changes something must carry an `Origin` header that matches the server, or it is `403 permission_denied`.

### Operations

Create, start, stop, suspend, resume, delete, and snapshot answer `202 Accepted` with an operation. Fork answers `202` with the operations it began. A `PATCH` that changes a running machine's `egress` makes an `update_egress` operation, which the machine's `operationId` names. A machine has at most one active operation. A second request gets `409 operation_conflict` with the active `operationId`, except delete, which replaces whatever is active, and stop, which replaces an `update_egress`.

### Idempotency

Routes marked **Key** need an `Idempotency-Key` header: 1 to 128 printable ASCII characters. A request without one is `400 bad_request`.

- The same key with the same method, path, and body returns the first response again. It does not act twice.
- The same key with a different method, path, or body is `409 idempotency_conflict`.
- A key belongs to the caller that sent it: the owner, or one agent token. Another caller's same key is a new key.
- Keys are kept 7 days.
- The key row and the operation row are written in one transaction, so a crash cannot leave one without the other.

Exec and file routes take no key. A retried exec runs the command again.

### Lists

`GET /v1/machines` and `GET /v1/operations` answer a page, newest first, and `nextCursor`, which is `null` on the last page. `nextCursor` is the position of the page's last row in a decimal string: a machine's `seq` ([domain](/hostbox/spec/domain/#machines)), or an operation's rowid. Passed back as `cursor`, it starts the next page below that position whether or not that row is still there. A tombstone [the purge](/hostbox/spec/ops/#the-purge) removes, or an operation [retention](/hostbox/spec/ops/#retention-of-operations) removes, between two pages so ends no listing early, and every row still there below the cursor comes. A rowid SQLite gives back after the newest operations go numbers a row newer than any the listing has shown, so it hides none. A `cursor` that is a row's id reads as that row's position while the row is there. Once the row is gone it is `400 bad_request`, whose message says to list again without a cursor. A page of live machines reads no tombstone, and a page of one machine's operations reads only that machine's, so each costs the same however many machines were deleted. A page of an `own` token's operations reads only the operations of machines that token made, through their `maker` ([domain](/hostbox/spec/domain/#operations)), so it costs the same however many operations other tokens made. A page from a cursor starts at that position, and reads none of the rows above it. Snapshots, secrets, and tokens are listed whole, and events are read by `seq`.

## Objects

### Machine

```json
{
  "id": "m_01jc3v8q2r5t7w9y0b2d4f6h8k",
  "name": "worker-acme-142",
  "state": "running",
  "desiredState": "running",
  "revision": 7,
  "operationId": null,
  "template": { "id": "base", "version": "2026-11-20.1", "digest": "sha256:9f2c...", "newerVersion": null },
  "spec": { "vcpus": 1, "memMiB": 512, "persistentDiskGiB": 5 },
  "storage": { "mountPath": "/data", "persistent": true, "limitEnforced": false, "usedBytes": 18350080 },
  "runtime": { "kind": "docker", "ready": true, "instanceId": "i_01jc3v8q3a...", "processesPreserved": false },
  "capabilities": { "suspend": false, "liveSnapshot": false, "diskLimit": false, "rootInGuest": false, "copyOnWrite": false, "desktop": false },
  "slotHeld": true,
  "priority": "batch",
  "idleAction": "stop",
  "idleAfterSeconds": 1800,
  "maxRunMinutes": 480,
  "startOnBoot": false,
  "deleteAt": "2026-11-20T14:00:00Z",
  "egress": { "mode": "none", "hosts": [] },
  "secrets": [],
  "metadata": { "project": "acme", "ticket": "142" },
  "env": {},
  "snapshotId": null,
  "tokenId": null,
  "lastError": null,
  "autoStoppedAt": null,
  "lastActivityAt": "2026-11-20T12:03:11Z",
  "runStartedAt": "2026-11-20T12:00:04Z",
  "readyAt": "2026-11-20T12:00:05Z",
  "createdAt": "2026-11-20T12:00:03Z",
  "updatedAt": "2026-11-20T12:03:11Z"
}
```

- `state` is one of `creating`, `starting`, `running`, `stopping`, `stopped`, `suspending`, `suspended`, `resuming`, `deleting`, `deleted`, `error`.
- `runtime.processesPreserved` is set after a start or a resume. It is `true` only after a resume that restored memory.
- `capabilities.desktop` is `true` when the template has a desktop.
- `template.newerVersion` is the version a create by the template's id alone gets, when the machine was made from another, and otherwise `null`. A machine keeps the version it was made from, so after an upgrade brings a new `base` or a build a new version, this names the machines that lack what the new one has. It is `null` for a version that `GET /v1/templates` says is `beforeInstall`, which is another's to keep, for a template with one version, and for a version the runtime no longer lists, which is gone from the host rather than older. The list and the read of one machine never wait on the runtime: they answer from the listing `hostboxd` holds, which it takes again at start, every 15 seconds, and on a create and `GET /v1/templates`, so a version built while `hostboxd` runs counts within 15 seconds, and at once after `hostbox template build`, which reads `GET /v1/templates` when it removes older versions. To move a machine's disk to the newest version, save a snapshot of it and create from the snapshot with `templateId`: the new machine has a copy of `/data`, where home is, its own id, and the settings that create gives it.
- `lastError` is `null` or `{ "code", "message", "at" }`. Its codes are in [the machine error table](/hostbox/spec/api/#machine-error-codes).
- `lastError.message` says in plain words what happened, and what was kept and what was lost, for a person who has never read this page. A runtime reason, when one is known, follows those words after `Cause:` ([operation error codes](/hostbox/spec/api/#operation-error-codes)); when no disk is seen, never made or gone, the reason stands alone and nothing says it was kept. `at` is when, and `null` on a row that holds no time. A later start does not clear `lastError`, so a machine that `startOnBoot` started again after a reboot still says that what ran in its memory is gone: a machine `running` with any code but `disk_over_limit` has started since, and `hostbox get` shows the time and the message on one line and, on the next, that it started again and when.
- `env` is what create was given. It is fixed at create.
- `tokenId` is the agent token that created the machine, or `null` when the owner did. It is fixed at create. A snapshot carries the same field. The host keeps that token's row while the machine is not deleted and while the snapshot is there, and a tombstone may name a token since removed ([retention](/hostbox/spec/ops/#retention-of-tokens)).

### Operation

```json
{
  "id": "op_01jc3v8q2s...",
  "machineId": "m_01jc3v8q2r5t7w9y0b2d4f6h8k",
  "type": "create",
  "state": "queued",
  "phase": "waiting_for_slot",
  "trigger": "api",
  "queuePosition": 3,
  "error": null,
  "createdAt": "2026-11-20T12:00:03Z",
  "updatedAt": "2026-11-20T12:00:03Z"
}
```

- `type`: `create`, `start`, `stop`, `suspend`, `resume`, `delete`, `snapshot`, `update_egress`.
- `state`: `queued`, `running`, `succeeded`, `failed`. An operation is `queued` while it waits for a slot.
- `phase`: `making_disk`, `waiting_for_slot`, `launching`, `waiting_ready`, `saving_memory`, `destroying`, `removing_disk`, `copying_disk`, or `null`.
- `trigger`: `api`, `idle`, `max_run`, `delete_at`, `reconciler`, `shutdown`.
- `queuePosition` is 1 for the next operation to get a slot. It is `null` when the operation does not wait.
- `error` is `null` or `{ "code", "message", "retryable", "retryAfterSeconds" }`. A failed operation's codes are in [the operation error table](/hostbox/spec/api/#operation-error-codes).
- `steps` is where the runtime's calls that make the disk and the instance spent their time, every attempt in order, each `{ "step", "ms" }` as [runtime](/hostbox/spec/runtime/#the-firecracker-runtime) names them, or `disk` and `launch` on a runtime that names none, `"failed": true` on the step a failed call was in, and `call`, which of the operation's calls it was in, from 1. A call's steps arrive with the next commit that writes the operation, so a succeeded operation has all of them, and an operation that ends any other way gets the steps of its last call once the converger sees it end. Steps not yet written when `hostboxd` stops are lost: an operation that ended as it stopped can lack its last call, and its split then adds up to less than the operation took. An operation keeps the steps of its first 10 calls and its last 10: past 20 calls, one `{ "step": "left_out", "calls" }` between them counts the calls left out. An operation with no such call has `[]`.
- A succeeded operation also has `machine`, the machine as it is now. A `snapshot` operation has `snapshotId`.

### Snapshot

```json
{
  "id": "sn_01jc3w0000...",
  "name": "acme-deps",
  "machineId": "m_01jc3v8q2r5t7w9y0b2d4f6h8k",
  "template": { "id": "base", "version": "2026-11-20.1" },
  "persistentDiskGiB": 5,
  "state": "ready",
  "sizeBytes": 412345678,
  "createdAt": "2026-11-20T12:10:00Z",
  "tokenId": null
}
```

`state` is `saving`, `ready`, `deleting`, or `missing`. A snapshot is `missing` while it is `ready` in the database and the reconciler's last tick did not find its copy whole, as when another tool removed its volumes, or on Docker its copy or its pool folder and not its seal. A create from it is refused with `409 operation_conflict`, not retryable, whose message names it and says to delete it; a create accepted before the tick that found it missing fails with `disk_failed`, whose message says so. A delete removes it, seal and all. A missing snapshot holds the [disk budget](/hostbox/spec/ops/#what-counts-as-disk-use) for what the host still holds of it. It is `ready` again once a tick finds the copy whole. `persistentDiskGiB` is the size of the disk it copied, and `sizeBytes` is what the copy takes on the host.

### Error

```json
{
  "error": {
    "code": "machine_not_running",
    "message": "machine is stopped; start it first",
    "requestId": "req_01jc3v9...",
    "retryable": false,
    "retryAfterSeconds": null,
    "operationId": null
  }
}
```

Branch on `code`, never on `message`. A response with `retryAfterSeconds` also has a `Retry-After` header. Some codes add one field, named in the table below.

## Errors

`hostbox/domain/errors.py` holds the only lists of codes in the code. There are three lists, because a code can appear in three places: an HTTP error body, a failed operation's `error`, and a machine's `lastError`. Each list has its own table on this page. A gate test compares each list with its table and fails when any pair differs. A code may be in more than one list.

### HTTP error codes

| Status | Code | Retryable | When |
|---|---|---|---|
| 400 | `bad_request` | no | Invalid JSON, a missing or invalid field, a value out of range, or a missing `Idempotency-Key`. The message names the field. Also a JSON body not whole 30 seconds after its first read ([security](/hostbox/spec/security/#agent-tokens)) |
| 400 | `unknown_field` | no | A body field the route does not define. The message names it and the closest known field |
| 400 | `spec_not_allowed` | no | A size above `[limits]` in the config, or one that can never fit the pool budget |
| 400 | `feature_disabled` | no | A value that is reserved for later, such as a secret with `delivery: "env"` |
| 401 | `missing_key` | no | No `Authorization` header and no cookie named `hostbox_...` |
| 401 | `invalid_key` | no | The token or the cookie is wrong, or the request holds only another host's cookie or one under a bare name, or the agent token is revoked or past its expiry |
| 401 | `invalid_ticket` | no | An access ticket is unknown, used, expired, or for another machine. Also a pairing code that is unknown, used, expired, or void |
| 403 | `permission_denied` | no | The `Host` is not allowed. A request has an `Origin` header, or a `Sec-Fetch-Site` other than `none` or `same-origin`. A body is not `Content-Type: application/json`, outside the file upload. A cookie request that changes something came from another origin. An agent token's scope does not allow the route, or the request names a secret or an egress host, or sets a delete deadline, that the scope may not. A `machine` token that sends `deleteAfterSeconds`, `egress`, or `secrets` on `PATCH`, whatever the value, null included. The owner token, or a token of scope `owner`, at `POST /mcp`. A token of scope `owner` asked for by any caller but the owner token sent as a bearer token. A token of scope `owner` revoking another one |
| 404 | `not_found` | no | No such machine, snapshot, operation, secret, or template, or no file that `agent` can read at the path. Deleted ones included, after the tombstone is purged, and an operation [retention](/hostbox/spec/ops/#retention-of-operations) removed |
| 404 | `missing_parent` | no | A file write's directory does not exist and `parents` is not `true` |
| 409 | `operation_conflict` | read `retryable` | Another operation is active (`operationId` names it), or the machine's state does not allow the request. A `PATCH` whose `If-Match` names another `revision`, not retryable: read the machine and send it again. Retryable when waiting would help |
| 409 | `idempotency_conflict` | no | The `Idempotency-Key` was used for a different request |
| 409 | `machine_not_running` | no | The request needs a running machine. The message begins `machine is <state>`, and says whether to start or resume it when either would help |
| 409 | `machine_not_stopped` | no | A snapshot or a fork needs a stopped machine |
| 409 | `delete_confirmation_required` | no | `X-Confirm-Delete` is missing or names neither the id nor the name. Nothing was deleted |
| 409 | `name_taken` | no | Another machine or snapshot has the name |
| 409 | `unsupported_on_runtime` | no | The host's runtime lacks a capability, or a desktop request names a machine whose template has none. The body adds `capability` |
| 409 | `desktop_not_running` | no | A desktop request before the desktop was started |
| 409 | `control_held` | yes | An agent desktop request while a person holds control. The body adds `controller` and `since`. `retryAfterSeconds` is 5 |
| 409 | `not_a_file` | no | A file read or write names a directory or a special file |
| 413 | `too_large` | no | A file upload over 1 GiB, exec `stdin` over 1 MiB, a `POST /v1/pair` body over 1 KiB, or any other JSON body over 1 MiB, 8 MiB at exec, counted as it is read ([security](/hostbox/spec/security/#agent-tokens)) |
| 429 | `quota_exceeded` | read `retryable` | The queue is full, or a token passed its request rate, or too many token checks failed (all retryable). The disk budget, the machine count, an agent token's machine limit, or a machine's 128 leases is reached (not retryable). The message says which |
| 429 | `concurrency_limit` | yes | Too many exec, file, or desktop requests at once, an agent token's ninth call in flight, or its 17th open event stream |
| 500 | `internal` | no | A bug. The `requestId` finds it in the log |
| 503 | `no_capacity` | yes | `failFast` was set and the machine would not be admitted now. The message says why, in the numbers of [`GET /v1/pool`](/hostbox/spec/ops/#the-pool-endpoint): each limit that is short, `held of maxInstances slots are held`, the memory it reserves, its `memMiB` and the runtime's `overhead_mib`, and how much of `memBudgetMiB` less `memReservedMiB` is free, or its `vcpus` and how much of `vcpuBudget` is free; or that machines waiting in the queue go first. `retryAfterSeconds` is 30 |
| 503 | `host_unavailable` | read `retryable` | The runtime cannot be reached, or `hostboxd` is draining, or the firewall table is down and does not load ([ops](/hostbox/spec/ops/#the-firewall-table)), or it started and has not yet compared the runtime with its rows within 25 seconds ([ops](/hostbox/spec/ops/#the-reconciler)), which is retryable. Retryable when an exec failed before its command reached the guest, which the runtime says with `NotSent`, because nothing ran. Not retryable once the command was handed over, because it may have run, or when a file write's rename had been sent, because the file may have changed |
| 507 | `no_space` | no | The disk filled during a file write |

### Operation error codes

These appear in the `error` of an operation that ended `failed`. They are never an HTTP status by themselves: the operation is read with a `200`.

| Code | Retryable | When |
|---|---|---|
| `superseded` | no | A delete replaced this operation, a stop replaced this `update_egress`, or a token revoked with `stopMachines` ended its wait for a slot |
| `start_failed` | yes | A start, or the start half of a create, gave up. The machine is `stopped` |
| `resume_failed` | no | A resume gave up, or the memory image was gone or could not be resumed. The machine is `stopped`, its processes are lost, and its memory image is removed |
| `suspend_failed` | no | The instance died before its memory was saved, or the save gave up. The machine is `stopped` |
| `disk_failed` | no | The disk could not be made or copied. A create leaves the machine in `error` |
| `egress_failed` | yes | An `update_egress` gave up: the proxy did not take the policy, or the machine left `running` or lost its instance first. It never starts an instance. The machine keeps the new `egress`, and its next start applies it. The same `PATCH` sends it again |
| `no_capacity` | yes | Reserved for a queued operation that is refused a slot. Nothing in v1 produces it after the `202` |
| `host_unavailable` | yes | A drain began while the operation waited for a slot. A queued resume is the exception: it waits out the drain, because giving up would drop its memory image. Or a create, start, resume, or suspend gave up while the engine listed volumes in part ([runtime](/hostbox/spec/runtime/#the-docker-runtime)). Such a create leaves the machine in `error`, to delete and make again |
| `internal` | no | A bug |

A failed operation carries the last runtime reason in `error.message` when one is available. For `start_failed`, it names the Docker engine refusal or the Firecracker boot step and cause. On Docker, a start whose template version is gone from the engine fails at once, and its message names the version, the likely cause, another tool's prune of unused images, and the way back, as [runtime](/hostbox/spec/runtime/#the-docker-runtime) says. The same reason reaches the CLI, the MCP error, and the end of the machine's `lastError.message` when it records the failure. It is one line of at most 300 characters, with control characters removed and stored secret values, tokens, and proxy placeholders redacted before truncation. Environment values are not redacted. Redaction makes one replacement pass, longest stored value first; values shorter than 8 characters match only outside longer words, because substring replacement of secrets that short destroys the diagnostic. When no runtime call failed, it names the host condition that prevented the start.

### Machine error codes

These appear in a machine's `lastError`. They say why it last left `running`, or failed to reach it, without being asked.

| Code | When |
|---|---|
| `instance_lost` | The reconciler found the instance gone. The message says whether every running machine on the host went at once, as when the host restarts, or this one alone while the host kept running |
| `oom_killed` | The runtime said the instance died for lack of memory |
| `start_failed` | A start gave up |
| `resume_failed` | A resume gave up |
| `suspend_failed` | A suspend became a stop |
| `disk_missing` | The disk is gone. The machine is in `error` until the runtime lists its disk again. Its message, and on Docker that of a start or a create from a snapshot that finds no disk, names the likely cause, another tool's prune of unused Docker volumes, and says to delete the machine or make it again from a snapshot |
| `image_missing` | The memory image is gone, or cannot be resumed, and is removed. The machine is `stopped` |
| `disk_over_limit` | The disk is larger than `persistentDiskGiB`. The machine keeps running |

## Routes

### Service

| Route | Does |
|---|---|
| `GET /healthz` | `{ "service": "hostboxd", "status": "ok", "version": "0.1.0" }`. No auth. `service` is how the installer tells `hostboxd` from another program on the port. `status` is `starting` until `hostboxd` has compared the runtime with its rows since it started, while other requests wait for that ([ops](/hostbox/spec/ops/#the-reconciler)), and `ok` after. It is `degraded`, with `reason`, the line [ops](/hostbox/spec/ops/#the-firewall-table) logs, while the firewall table is down and does not load |
| `GET /v1/host` | The host, its runtime, and the pool budget. See below |
| `GET /v1/pool` | Live pool state. See [ops](/hostbox/spec/ops/#the-pool-endpoint) |
| `GET /metrics` | Prometheus text format |
| `GET /v1/templates` | `{ "templates": [{ "id", "version", "digest", "desktop", "minMemMiB", "vcpus", "egressHosts", "built": true, "bytes", "machines", "snapshots", "beforeInstall" }] }`. `vcpus` is what a create without `vcpus` gets, 1 unless the template asks for more. `egressHosts` is the template's default allowlist, which may be `[]`. `bytes` is what the version takes on the host: on Firecracker the blocks its root takes, on Docker the image's size as the engine reports it, which counts the layers it shares with `base` and with other versions, so it is what the version takes alone and not what removing it gives back, which `POST /v1/admin/gc` reports, and `null` where the runtime cannot say. `machines` and `snapshots` count the machines in any state but `deleted` and the snapshots that name the version. `beforeInstall` is true for a Docker version that was on the engine before this install, as [runtime](/hostbox/spec/runtime/#the-docker-runtime) says, and false otherwise |
| `GET /v1/operations/{id}?wait=25s` | One operation. With `wait` (at most `30s`), the request waits until the operation changes or ends. A `machine` token reads only those it asked for |
| `GET /v1/operations?machineId=&state=&limit=&cursor=` | Operations, newest first. An `own` token gets only those of machines it made |
| `GET /v1/events/stream?machineId=` | Server-sent events, one per row of the `events` table, in `seq` order: `id` is `seq`, `event` is `kind`, and `data` is `{ "seq", "at", "kind", "machineId", "operationId", "data" }`. `Last-Event-ID` resumes after that `seq`. One older than the oldest row [retention](/hostbox/spec/ops/#retention-of-events) kept resumes at that row, and the first block names the `seq` before it rather than the one sent, so a client that compares the two knows the rows between are gone. Without it the stream starts at the newest row. The first block is an `id` line alone, naming where it starts. A `: ping` comment follows each batch and comes every second while nothing happens. Each ping comes after an `id` line alone, naming the last row read, so a client on one machine moves past rows it was not sent. `machineId` takes an id or a name. An `own` token is sent only rows of machines it made, and no row without a machine |
| `POST /v1/admin/reap` | Run the reaper and the reconciler now, and measure the disks whatever the age of the last measurement ([ops](/hostbox/spec/ops/#disk)). Answers their report: `{ "reaper": { "actions": [{ "machineId", "operationId", "type", "trigger" }], "staleWrites": 0 }, "reconciler": { "repairs": [{ "machineId", "repair" }], "orphans": { "instances": [], "disks": [], "snapshots": [] }, "foreign": [{ "kind", "name", "installId" }] } }`. `repair` is a machine error code, `image_removed`, or `disk_found`. `orphans.instances` names what this run destroyed. `disks` and `snapshots` name what exists now and was left alone |
| `POST /v1/admin/drain` | Refuse new starts and stop every running machine. Body `{ "resume": true }` ends the drain. Answers the host object, as `GET /v1/host` does |
| `POST /v1/admin/gc` | Remove orphans. Body `{ "disks": true, "snapshots": true, "templates": true }` names the kinds to remove, and a kind left out is only listed; `templates` may instead be a list of template ids, which removes the unnamed versions of those alone. Answers `{ "removed": { "disks": [], "snapshots": [], "templates": [{ "id", "version", "bytes" }] }, "orphans": { "disks": [], "snapshots": [], "templates": ["<id>@<version>"] }, "orphanBytes": { "<id>": 0 }, "kept": [{ "id", "version", "reason" }] }`, with `orphans` read after the removal. `orphanBytes` gives each orphan disk and snapshot left the bytes it holds, as `orphans.bytes` of [the pool endpoint](/hostbox/spec/ops/#the-pool-endpoint) counts them, and `hostbox admin gc` prints it beside the name. `kept` lists each version this call tried to remove and the runtime kept, with the runtime's reason, and each orphan disk and snapshot it kept, as `{ "id", "reason" }`, which `hostbox admin gc` prints. A disk with an instance on it stays. An orphan template is a version that no machine in any state but `deleted` and no snapshot names, other than each template's newest and any version of `base`, which an upgrade prunes ([hosts](/hostbox/spec/hosts/#running-it-again)). The names are read in a write to the store and the versions marked before any is removed, so a create committed first keeps its version, and a create that chose a version from a listing taken before its removal ended is `404 not_found`. A version the runtime cannot remove stays listed: on Docker, one this install did not build, and one whose tag the engine keeps ([runtime](/hostbox/spec/runtime/#removing-a-template-version)). `bytes` is what the removal gave back. Foreign objects can be neither listed here nor removed |
| `POST /v1/admin/pair` | Make a pairing code. See [Pairing](/hostbox/spec/api/#pairing) |
| `POST /v1/pair` | Trade a pairing code for a new agent token. No auth |

`GET /v1/host`:

```json
{
  "installId": "0b9c...",
  "hostname": "devbox",
  "arch": "arm64",
  "runtime": { "kind": "docker", "version": "29.9.2" },
  "capabilities": { "suspend": false, "liveSnapshot": false, "diskLimit": false, "rootInGuest": false, "copyOnWrite": false },
  "isolation": { "boundary": "shared_kernel", "nested": false, "statement": "Isolation: shared kernel. ..." },
  "pool": { "maxInstances": 4, "memBudgetMiB": 2304, "vcpuBudget": 4, "maxQueue": 1000 },
  "limits": { "maxMachineMemMiB": 2048, "maxMachineVcpus": 2, "diskBudgetGiB": 20 },
  "draining": false
}
```

Once `hostboxd` knows the address its `/mcp` is reached at, the object also carries `"mcp": { "url": "https://box.tailnet.example/mcp", "reach": "tailnet" }`. `reach` is `local` when only this computer can reach the address, `tailnet` when `tailscale serve` is on, and `public` only after `hostbox host expose --public`.

`isolation.boundary` is `vm` on Firecracker and `shared_kernel` on Docker. `nested` is `true` when the host is itself a virtual machine. `statement` is the text the installer printed, from [hosts](/hostbox/spec/hosts/#the-isolation-statement). A client that must not run on a shared kernel checks `boundary` before it creates a machine.

| `POST /v1/session` | Trade a pairing code or the owner token for the dashboard's cookie. No auth. See [The dashboard session](/hostbox/spec/api/#the-dashboard-session) |
| `GET /` | The [dashboard](/hostbox/spec/ops/#the-dashboard) as HTML. With no live cookie it is the sign-in form |
| `GET /m/{id}` | The [machine page](/hostbox/spec/ops/#the-dashboard) as HTML, by id or name. With no live cookie it is the sign-in form |
| `GET /m/{id}/screen` | The [viewer](/hostbox/spec/desktop/#watching) of a machine's screen as HTML, by id or name. With no live cookie it is the sign-in form |
| `GET /web/{name}` | The viewer's scripts, `screen.js` and `rfb.js`, as `text/javascript`. Any other name is `404 not_found` |
| `POST /mcp` | MCP over HTTP, for agent tokens. See [MCP over HTTP](/hostbox/spec/api/#mcp-over-http) |

The Docker `dev` template appears after `hostbox template build dev` on a host with `base` built. It has `desktop: false`, `minMemMiB: 1024`, and `egressHosts: []`. Its version is the first 12 hex digits of its image digest, as for `base`. [Runtime](/hostbox/spec/runtime/#templates) lists its toolchain versions and the writable cache paths. A create with `templateId: dev` defaults to 1024 MiB; fetching packages requires the owner to select `allowlist` and supply their hosts.

### Pairing

Pairing gives a new client an agent token of its own without the token ever being printed or put in a command line. The owner token never leaves the host.

`POST /v1/admin/pair` needs the token. It answers `{ "code": "7K3M-Q9XA", "expiresAt": "..." }`. The code is 8 characters of Crockford base32, shown in two groups, and lasts 600 seconds (a guess). Making a code voids the one before it. `hostboxd` keeps only a hash of the code, in memory, so a restart voids it too.

`POST /v1/pair` needs no token. Body `{ "code": "7K3M-Q9XA", "machineId": null }`. Only `code` is required. It answers `200` with `{ "token": "hba_...", "installId": "0b9c...", "hostname": "devbox" }` and voids the code. A wrong code is `401 invalid_ticket`. The fifth wrong code voids the live one, so a guesser gets five tries at 40 bits. A body over 1 KiB is `413 too_large` and spends no try, because this route reads a body before any token is checked.

The token it answers is new: a token named `paired-` and 10 characters, with the defaults of `POST /v1/admin/tokens`, of scope `own`, or of scope `machine` when the body names a machine. A machine that does not exist is `404 not_found`, and the code is spent. Each pairing makes one more token, which `hostbox token ls` lists and `hostbox token revoke` ends. A paired client reaches only the routes that have a tool, as any [agent token](/hostbox/spec/api/#tokens) does: what has no tool is done on the host.

### The dashboard session

`POST /v1/session` needs no token. Body `{ "code": "7K3M-Q9XA" }` or `{ "token": "hbo_..." }`. It answers `204` and sets `hostbox_session_<id>`, which lasts 30 days (a guess). Reached by a name from `allowed_hosts`, whose page is https, the cookie is also `Secure`, so the browser never sends it to plain http on that name. The browser never holds the owner token. A code is spent by its first use here or at `POST /v1/pair`, and the two routes share the count of five wrong codes and the 1 KiB body limit. An agent token is `401 invalid_key` here: the dashboard is the owner's. `sudo hostbox token rotate-owner` ends every session. A code from [`POST /v1/machines/{id}/desktop/view`](/hostbox/spec/api/#desktop) sets `hostbox_link_<id>` instead, which opens that machine's viewer and nothing else, as [desktop](/hostbox/spec/desktop/#a-link-to-watch) says; a live session cookie is used before it.

`<id>` is the first 8 hex digits of the SHA-256 of `hostbox cookie <installId>`, so it shows nothing of the install id, and it stays the same across an upgrade and a rollback, which keep the install id. A browser keeps cookies by host name and not by port, so every page it opens on `127.0.0.1` shares one jar: the local `hostboxd`, each viewer port `hostbox mcp` opens for an `ssh://` host, and a forward the owner opens. With a name per install, signing in to one host leaves another's cookie in place, and each host reads only its own two names. The browser still sends every cookie in the jar to every port, so a host sees another's cookie, which opens nothing there: it is signed with its own host's owner token and read only under its own host's name. A cookie under a bare name, `hostbox_session` or `hostbox_link`, opens nothing. A page is the sign-in form when no cookie of this host's is live, and a request with no cookie of this host's but another named `hostbox_...` is `401 invalid_key`, on which the viewer reloads to that form, which asks for a `hostbox pair` code.

### Signing in at /mcp

A client that cannot hold a fixed token signs in with OAuth 2.1, and `hostboxd` is its own authorization server. A sign-in gets an agent token of scope `own`, so it reaches what any `own` token reaches and no more. [Security](/hostbox/spec/security/#signing-in-with-oauth) has the threats and what meets each. A bearer token works at `/mcp` as before.

| Route | Does |
|---|---|
| `GET /.well-known/oauth-protected-resource/mcp`, `GET /.well-known/oauth-protected-resource` | `{ "resource": "<origin>/mcp", "authorization_servers": ["<origin>"], "bearer_methods_supported": ["header"] }`, as RFC 9728 says |
| `GET /.well-known/oauth-authorization-server` | RFC 8414's metadata: `issuer` is `<origin>`, the three endpoints below, `response_types_supported` `["code"]`, `grant_types_supported` `["authorization_code", "refresh_token"]`, `code_challenge_methods_supported` `["S256"]`, `token_endpoint_auth_methods_supported` `["none"]`, `authorization_response_iss_parameter_supported` `true`, and `client_id_metadata_document_supported` `true` |
| `POST /register` | Registration, RFC 7591. A JSON body with `redirect_uris`, 1 to 5, each `https`, or `http` to `127.0.0.1`, `[::1]`, or `localhost`, at most 512 characters, with no fragment, and `client_name`, at most 64 characters. Other fields are ignored. Answers `201` with `client_id`, `client_name`, `redirect_uris`, `token_endpoint_auth_method` `none`, `grant_types`, `response_types`, and `client_id_issued_at`. `client_id` is `hbc_` and the name and addresses in URL-safe base64, so `hostboxd` keeps nothing for a registration |
| `GET /authorize` | The consent page, as HTML. See below |
| `POST /authorize` | The consent page's form, which approves with a pairing code or denies |
| `POST /token` | A form body: `grant_type=authorization_code` with `code`, `client_id`, `code_verifier`, `redirect_uri`, and `resource`, or `grant_type=refresh_token` with `refresh_token`, `client_id`, and `resource`. Answers `{ "access_token": "hba_...", "token_type": "Bearer", "expires_in", "refresh_token": "hbr_..." }` with `Cache-Control: no-store` |

None needs a token. `<origin>` is the address the request reached `hostboxd` by: `https://` and a name from `allowed_hosts`, or `http://` and loopback, and a `Host` that is not allowed is refused first, so no request names another origin. They refuse a browser as every route does, except that `GET /authorize` takes a link followed from another site and the form posts from its own page. Their errors are OAuth's, not [hostbox's](/hostbox/spec/api/#error): `/register` and `/token` answer `400` with `{ "error", "error_description" }`, where `error` is `invalid_redirect_uri` or `invalid_client_metadata` at `/register`, and `invalid_grant`, `invalid_target`, or `unsupported_grant_type` at `/token`.

**The consent page.** `GET /authorize` takes `response_type=code`, `client_id`, `redirect_uri`, `code_challenge` with `code_challenge_method=S256`, `state`, and `resource`. A `client_id` that is not a registration, or a `redirect_uri` that is not exactly one it registered, stops on a page that says so and sends the browser nowhere. A `redirect_uri` left out stands for the registered one when there is one. Once both are good, a refusal goes back to `redirect_uri` with `error`, `state`, and `iss`: `unsupported_response_type`, `invalid_request` without PKCE S256, or `invalid_target` for a `resource` that is missing or other than `<origin>/mcp` or `<origin>`: the scheme and host in any case, the path exactly, no query. At `/token`, `resource` may be left out, since the code or refresh token already names this server; when sent it must match the same way. The page names the client, the host of its document when it signed in by one, with its `client_name` as the client's own word, the host, what the client may do, when that ends, and the origin the browser goes back to, which it asks the owner to check since the name is only what the client says, with a warning when that is loopback. It asks for a code from `hostbox pair`, with Approve and Deny. Approve spends the code as `POST /v1/pair` would, sharing its count of five wrong tries, and sends the browser back with `code`, `state`, and `iss`. A wrong code shows the page again with `401`. Deny sends back `error=access_denied`. The page carries `X-Frame-Options: DENY` and a policy that runs no script and posts only to `hostboxd` and the client's address.

**A client's own document.** A `client_id` that begins `https://` is the address of the client's Client ID Metadata Document, and needs no registration. It must have a host and a path other than `/`, at most 512 characters, and no user, fragment, or `.` or `..` segment, or the sign-in stops on the page as for an unknown client, and nothing is fetched. `hostboxd` resolves the host once, and stops unless every address it gets is public: not loopback, private, link-local, CGNAT, multicast, unspecified, broadcast, reserved, or a metadata address, in IPv4 or IPv6, nor an IPv6 form that carries such an IPv4 address, mapped, NAT64, 6to4, or Teredo. It then sends one `GET` to the first of those addresses, with the host's name as `Host` and in TLS, and the certificate checked against that name, so no second lookup can move it. The request sends no cookie and no credential, uses no proxy from the environment, and follows no redirect, and the answer must be `200`, `application/json`, uncompressed, at most 5120 bytes, and a JSON object, all within 5 seconds of the lookup's start, with at most 8 such fetches at once. A name's lookup cannot be stopped once it runs, so a lookup past those 5 seconds still counts against 8 lookups at once, on threads of its own, until it ends; a sign-in past either bound is refused with "try again". The document's `client_id` must equal the address exactly, its `redirect_uris` must hold 1 to 5 addresses under the rules of `POST /register`, its `client_name`, if any, at most 64 characters, and its `token_endpoint_auth_method`, if any, `none`. `redirect_uri` must then be exactly one of those, as for a registration. Any of these that fails stops on the page, saying which and naming the host, and sends the browser nowhere. `hostboxd` keeps no document, whatever its `Cache-Control` says: the page and its form's post each read it again, so a change to it holds at once, and a sign-in makes two such requests. A code is bound to that `client_id`, so `/token` takes it only from the same address, and a refresh token holds its hash as for a registration. These are the only requests `hostboxd` makes to an address a client names, and no rule of the spec limits where `hostboxd` itself connects: a sign-in by document makes HTTPS requests from the host to the client's own address, through the host's own network and firewall, never a guest's egress.

**What a sign-in gets.** A code lasts 60 seconds and its first trade spends it, right or wrong. A code traded again is `invalid_grant`, and while `hostboxd` remembers the code, at least 11 minutes from its approval and never across a restart, it also revokes what the first trade made. A good trade makes a token named `oauth-`, the client's name in at most 20 lowercase letters, digits, and dashes, a dash, and 6 characters, of scope `own` with 4 machines. `access_token` is that token's value, so `hostbox token ls` lists the sign-in and `hostbox token revoke` ends it at once. `refresh_token` holds the token's id, a hash of the access token, a hash of the client id, and when the sign-in ends, 90 days after the code was traded, signed with the owner token. A refresh gives the token a new value and an expiry an hour away, never past those 90 days, so the token's `expiresAt` is when the current access token ends. A refresh token whose access token was replaced since was used before: it is `invalid_grant` and revokes the token. A sign-in ends when its token is revoked, when its 90 days pass, when `sudo hostbox token rotate-owner` changes the key, or when [retention](/hostbox/spec/ops/#retention-of-tokens) removes a token that holds no machine 7 days after it ended, and then the client asks the owner again.

### Tokens

All three need the owner token, a token of scope `owner`, or the dashboard's cookie. No other agent token can make, list, or revoke tokens.

| Route | Does |
|---|---|
| `POST /v1/admin/tokens` | Body `{ "name", "scope": "own", "machineId": null, "maxMachines": 4, "expiresInDays": 90 }`. Only `name` is required. `maxMachines` is 1 to 9223372036854775807, the most the store holds. `scope` is `own`, `machine`, or `all`, and `machine` needs `machineId`. `expiresInDays` is 1 to 365, or `null` for no expiry on `own` and `machine`. `scope` may also be `owner`, which only the owner token makes, sent as `Authorization: Bearer` and not the dashboard's cookie, for [the owner's own computer](/hostbox/spec/security/#the-owners-own-computer). An `all` token must have an expiry. `null` with `all` is `400 bad_request`. So is `hostbox token create --all --expires never`, and so is an `owner` token with no expiry. Answers `201` with the token object and `"token": "hba_..."`. This is the only response that ever carries the value. A name in use is `409 name_taken` |
| `GET /v1/admin/tokens` | `{ "tokens": [...] }`, revoked ones included for 7 days. `?madeBy=REF` answers only the ones the token REF made, and `"maker"`, REF's token object, found among every token the host keeps, which holds a maker for as long as it keeps any token the maker made, however long ago the maker was revoked ([retention](/hostbox/spec/ops/#retention-of-tokens)). REF is an id, or a name only one token the host keeps has: a name more than one of them has is `400 bad_request`, naming their ids, and an unknown one is `404 not_found`. A token retention removed no longer shares its name, since nothing it made is left to answer with |
| `DELETE /v1/admin/tokens/{id}` | Revoke. `{id}` is the id or the name. Body `{ "stopMachines": false }`. Answers the token object. A second revoke answers the same |

The token object:

```json
{
  "id": "tok_01jc3v8q2r5t7w9y0b2d4f6h8k",
  "name": "laptop-claude",
  "scope": "own",
  "machineId": null,
  "maxMachines": 4,
  "machines": 2,
  "createdAt": "2026-11-20T12:00:03Z",
  "expiresAt": "2027-02-18T12:00:03Z",
  "lastUsedAt": "2026-11-20T12:03:11Z",
  "revokedAt": null,
  "madeBy": null
}
```

`machines` counts the machines it made that are not deleted. `lastUsedAt` is written at most once a minute, after the answer to that use, so a list made at once can miss it. `madeBy` is the id of the token of scope `owner` that made it, fixed at create, and `null` when the owner token, the dashboard, or a pairing made it, or it was made before schema 5.

### Machines

| Route | Key | Does |
|---|---|---|
| `POST /v1/machines` | yes | Create. `202` with a `create` operation |
| `GET /v1/machines?metadata=k:v&state=&limit=&cursor=` | | `{ "machines": [...], "nextCursor": null, "scope": "own" }`. `metadata` repeats. `limit` is 1 to 200, default 50. `scope` is the scope of the agent token that asked, `own`, `all`, or `owner`, and `null` for the owner token and the dashboard, so a client can say that an `own` token's list holds only the machines it made |
| `GET /v1/machines/{id}` | | One machine |
| `GET /v1/machines/{id}/metrics?since=1h` | | `{ "samples": [{ "at", "memBytes", "memLimitBytes", "cpuSeconds", "pids", "diskUsedBytes" }] }`, one every 30 seconds, kept 24 hours in memory ([ops](/hostbox/spec/ops/#metrics)). `since` is a number and `s`, `m`, or `h`, at most `24h`, default `1h` |
| `GET /v1/machines/{id}/egress` | | `{ "connections": [{ "at", "host", "port", "result", "bytesOut", "bytesIn" }], "kept": 100, "since", "reason" }`: the machine's last 100 connections through the egress proxy, newest first, kept as [security](/hostbox/spec/security/#what-hostbox-records) says. `result` is `allowed`, `refused`, or `substituted`, as the proxy counted the connection. `since` is when the proxy began this machine's log, and `reason` is `null`. With no log, `connections` is empty, `since` is `null`, and `reason` says why: the machine's egress is `none`, the proxy holds no entry for it because it is not running, the proxy did not answer, or the proxy is older than `hostboxd` and keeps no log until it is replaced |
| `PATCH /v1/machines/{id}` | yes | Change settings. `200` with the machine |
| `DELETE /v1/machines/{id}` | yes | Delete the machine and its disk. `202` with a `delete` operation. Needs `X-Confirm-Delete` with the id or the exact name |
| `POST /v1/machines/{id}/start` | yes | `stopped` to `running`. `202` with a `start` operation |
| `POST /v1/machines/{id}/stop` | yes | `running` to `stopped`. Body `{ "timeoutSeconds": 10 }`, 0 to 600, default 10 (a guess): how long process 1 gets to exit after `SIGTERM` before it is killed. The value is stored on the operation, so it survives a restart of `hostboxd` |
| `POST /v1/machines/{id}/suspend` | yes | `running` to `suspended`. `409 unsupported_on_runtime` without the capability |
| `POST /v1/machines/{id}/resume` | yes | `suspended` to `running` |
| `POST /v1/machines/{id}/fork` | yes | Body `{ "name", "count": 1 }`. Only `name` is required: 1 to 61 of the name characters. `count` is 1 to 5. Makes machines named `name-1` to `name-N` from a `stopped` machine, each with its template, size, settings, and a copy of its disk, `desiredState` `stopped`, and no `deleteAt`. `202` with `{ "operations": [...], "copyOnWrite": false }`: the new machines' `create` operations in name order, and `capabilities.copyOnWrite`, which says whether each disk was a metadata copy. The parent's `snapshot` operation saves a snapshot named by its id, which no name a caller sends can be, and the snapshot is removed once the last create from it ends: from that commit it is not listed, and a request that names it is `404 not_found`, while its copy on the host is removed after. If that removal fails, the snapshot is listed again as `deleting`, since it still counts against the disk budget, and `DELETE` asks for the removal again. Each new machine counts against an `own` token's `maxMachines`, and the disks and the snapshot against `limits.diskBudgetGiB`. A name in use is `409 name_taken`, and nothing is made |

Create body. Every field is optional, so `{}` is valid.

| Field | Type | Default | Range |
|---|---|---|---|
| `name` | string | `m-` and 8 hex digits | 1 to 63 of `a-z`, `0-9`, `-`, starting with a letter or digit |
| `templateId` | string | `base` | A built template, optionally `id@version` |
| `snapshotId` | string | none | Start the disk from this snapshot, by id or name. Its template is used unless `templateId` is sent. `409 operation_conflict` unless it is `ready`, retryable while it is `saving` |
| `vcpus` | integer | The template's `vcpus`, or fewer when `limits.maxMachineVcpus` or the pool's vCPU budget is smaller | 1 to `limits.maxMachineVcpus` |
| `memMiB` | integer | 512, or the template's `minMemMiB` if larger | The template's `minMemMiB` to `limits.maxMachineMemMiB` |
| `persistentDiskGiB` | integer | 5, or less where the disk budget holds less | 1 to 100. Where disks are limited, the default is what the [disk budget](/hostbox/spec/ops/#disk) can still give, in whole GiB, at most 5 and never under 1, so the first desktop made with defaults fits a small pool; the machine's `persistentDiskGiB` says what it got. A size that is sent stays exact: one above `disk_budget_gib` is `400 spec_not_allowed`, "persistentDiskGiB is N; this host allows at most B", and where disks are limited one that the budget no longer holds is `429 quota_exceeded`. From a snapshot, the default is the snapshot's, and a smaller size is `400 bad_request` |
| `desiredState` | string | `running` | `running` or `stopped` |
| `priority` | string | `batch` | `batch` or `interactive` |
| `idleAction` | string | `stop` | `stop`, `suspend`, `none` |
| `idleAfterSeconds` | integer | 1800 | 60 to 86400 |
| `maxRunMinutes` | integer | 480 | -1 for unlimited, or 1 to 10080 |
| `startOnBoot` | boolean | `false` | `true`: when a host reboot or an engine restart ends the machine's run, the reconciler starts it again, as [ops](/hostbox/spec/ops/#crash-recovery) says |
| `deleteAfterSeconds` | integer | never | 60 to 2592000 |
| `egress` | object | `{ "mode": "none" }` | `mode` is `none` or `allowlist`. `hosts` is up to 64 exact hostnames. With `allowlist`, the machine's `hosts` are the template's `egressHosts` and then the hosts sent, each once, fixed at create, and together at most 64, or `400 bad_request`. A template whose list names anything but exact lower-case hostnames is not listed as a template |
| `secrets` | string[] | `[]` | Names of secrets. Needs `egress.mode` `allowlist` |
| `env` | object | none | Up to 64 names of `^[A-Za-z_][A-Za-z0-9_]{0,127}$`. Not `PATH`, `HOME`, `USER`, names that start with `HOSTBOX_` or `LD_`, the names that run code when a shell or the loader starts (`BASH_ENV`, `ENV`, `BASHOPTS`, `SHELLOPTS`, `PS4`, `GCONV_PATH`), the billing names `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, and `CODEX_API_KEY`, or the names that pick or skip a proxy (`HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, and `NO_PROXY`, in capitals or in lower case), which hostbox sets. Readable in the guest, so not for secrets. Stored on the machine and applied to every exec, and to nothing that runs as `init` ([attack 21](/hostbox/spec/isolation/#the-attacks)) |
| `metadata` | object | `{}` | Up to 32 keys of 1 to 64 `[A-Za-z0-9_.-]`, values up to 512 characters |
| `failFast` | boolean | `false` | `true`: answer `503 no_capacity` now if the machine would not be admitted now, and create nothing |

The guest's environment is built in this order, and a later source wins a name: the template's defaults, its image's `ENV`, the machine's `env`, the placeholders of its selected secrets, and hostbox's own variables (`HOME`, the proxy and certificate variables, and every `HOSTBOX_` name), on every runtime, so an image's own `ENV HOME` does not stand. A machine whose `env` has the name of one of its selected secrets therefore gets the placeholder.

Every stop that nobody sent a `timeoutSeconds` for uses a fixed grace period. A stop by the reaper, by `hostbox down`, or by a drain gives process 1 10 seconds. A delete, a suspend's teardown after the memory is saved, a stop that replaces a failed start or resume, and the reconciler's destroys give it 0. Before process 1's grace period, a stop with one above 0 gives a desktop's screen up to 70 seconds to end, which a browser slow to quit, as one just resumed is, can take ([desktop](/hostbox/spec/desktop/#what-runs-in-the-guest)).

`PATCH` takes `name`, `priority`, `idleAction`, `idleAfterSeconds`, `maxRunMinutes`, `startOnBoot`, `deleteAfterSeconds` (0 clears it), `egress`, `secrets`, and `metadata` (replaces the labels). Size and template are fixed in v1. A change to `egress` applies to a running machine when the proxy acknowledges it, and the operation `update_egress` reports it. A change to `secrets` applies at the next start, because the guest's environment is fixed when the instance is made. `PATCH` with `egress` on a `running` machine answers the machine with `operationId` naming its `update_egress`, which sends the proxy the new hosts with no restart. It changes `egress.hosts` alone: a new `egress.mode` on a machine that is not stopped is `409 operation_conflict`, because a guest's network is fixed when it starts. `egress` while another operation is active is `409 operation_conflict`, retryable, with its `operationId`. On a stopped machine the change applies at the next start. `PATCH` with `If-Match` and a `revision` changes nothing unless the machine's `revision` is that one, so a client that reads the machine's hosts and sends them back with one more loses no other write between the two. Any write to the machine moves its `revision`, the record of an exec's activity included.

How each lifecycle request answers by state:

| Request | Accepted in | Otherwise |
|---|---|---|
| start | `stopped` | `running`: `200` with the machine, nothing to do. Any other state: `409 operation_conflict` |
| stop | `running` | `stopped`: `200`. `suspended`: `409 operation_conflict`, resume or delete it. Transitional: `409 operation_conflict`, retryable |
| suspend | `running` | `suspended`: `200`. Others: `409 operation_conflict` |
| resume | `suspended` | `running`: `200`. `stopped`: `409 machine_not_running` with "start it" |
| delete | every state but `deleting` and `deleted` | `deleting`: `202` with the active delete. `deleted`: `404 not_found` after replay of the key |
| snapshot | `stopped` | `409 machine_not_stopped` |
| fork | `stopped` | `409 machine_not_stopped` |

Delete replaces an active operation, and stop replaces an active `update_egress`. The replaced operation ends `failed` with `superseded`.

### Exec

`POST /v1/machines/{id}/exec` runs one command as the `agent` user and answers when it exits.

| Field | Type | Notes |
|---|---|---|
| `cmd` | string | Run with `bash -lc --`, so a string that starts with `-` is a command, as it is at a prompt, and not an option to bash. At most 64 KiB. Set this or `argv` |
| `argv` | string[] | Run with no shell. Each element arrives as sent |
| `cwd` | string | Absolute. Default `/data/home`. One that is not a directory in the machine is `400 bad_request`, and the command does not start |
| `envs` | object | Set for this command only. The names `env` refuses at create are refused here |
| `stdin` | string | UTF-8, at most 1 MiB. Then end of file |
| `timeoutSeconds` | integer | Default 60, at most 600. On timeout the process group is killed and `exitCode` is 124 |

```json
{ "id": "ex_01jc...", "stdout": "hello\n", "stderr": "", "exitCode": 0, "signal": null,
  "timedOut": false, "truncated": false, "oomKilled": false, "durationMs": 41 }
```

- A non-zero exit code is a `200` result, not an error.
- `egressRefused` is in the result only when the command exited with anything but 0 on an `allowlist` machine and the egress proxy refused it a connection while it ran: each host and port once, as `"github.com:443"`, oldest first, from [the machine's log](/hostbox/spec/api/#machines). `hostboxd` reads the log once, after the command ends, for at most 2 seconds, and a read that fails or runs out adds nothing and changes nothing else. A streamed exec's `exit` event carries it the same way. `hostbox exec`, buffered or streamed, then writes one line to stderr after the command's output, on a line of its own, naming at most 3 of the hosts, `and N more`, the `hostbox set MACHINE --allow HOST` for each hostname on port 443, the only kind the proxy reaches, that the proxy reaches nothing else when any other is named, and `hostbox egress MACHINE`. Its stdout and exit code stay the command's, and with `--json` it prints the field as the answer gives it and no line.
- `stdout` and `stderr` keep their first 1 MiB each. `truncated` says when either was cut. Bytes that are not UTF-8 become U+FFFD.
- The machine must be `running`, or the answer is `409 machine_not_running`. The API does not wake a machine. The `exec`, job, and file tools, `desktop_start`, `desktop_screenshot`, `desktop_action`, `desktop_view`, and the browser tools, and `hostbox exec`, `push`, `pull`, and `jobs`, answer `machine_not_running` by calling start or resume, waiting up to `wait_seconds`, and making the call once. A machine already `starting` or `resuming` is not asked again: the call waits for that operation, and a start or resume refused `operation_conflict` because another call's wake got there first waits for the operation the refusal names. So calls at once wake a machine once, and one found `running` by then is called again. A caller that may not read that operation, such as a `machine` token joining another token's wake, reads the machine instead until it is no longer `starting` or `resuming`, and its `woke` has no `operationId`, even when the machine is `running` by its first read after the operation is refused it, since the call still waited for that wake; a wake still running at the end of `wait_seconds` is then answered by the call's own refusal. The wake and the call after it name the machine by the id the read after the refusal found, so a rename meanwhile moves neither to another machine. A machine in any other state, or one whose active operation is not a start or a resume, such as one being deleted, is not woken, and the call's own refusal stands. The wake is the caller's start or resume, so a caller that may not start the machine, or a pool with no room for it, is refused as that start would be, with nothing woken. So every tool that runs something in the guest, reads its screen, or shows it to a person wakes the machine. `desktop_status`, `desktop_stop`, `desktop_request_human`, and `desktop_clear_request` do not: each is about a screen that runs now, a stopped machine runs none, and a start brings none back. A resume brings back the screen a suspend kept, so after a wake by resume each screen tool acts on it. After a wake by start `desktop_screenshot`, `desktop_action`, and the browser tools answer `desktop_not_running`, whose `next` is to call `desktop_start` and then the tool again, and `desktop_view` answers its link, which shows that the screen is not started, with `next` saying to call `desktop_start`. A tool's result or refusal after a wake carries `woke`, `{ "type", "operationId", "waitedMs" }`: the start or resume it waited for, and the whole milliseconds from the read of the machine to that operation's end, on the client, queue included. Calls that waited for one wake name the same operation. A screenshot's `woke` is a JSON text after its image. `wait_seconds` bounds the wake: a wake still running at the end of it is answered as its operation, and the call after it runs under its own limits, such as `timeout_seconds`. Only `wait_job` spends one `wait_seconds` on both the wake and the job. The CLI has no `wait_seconds` and waits as `hostbox start` does, except `hostbox jobs wait --timeout`, which spends the timeout on the wake and the job and exits 124 if the wake is still running. After a wake it says what it did in one line on stderr, `hostbox: demo was stopped; started it` or `hostbox: demo was suspended; resumed it`, since the machine holds a slot from then on. A caller that must not wake a machine calls the route. A start that wakes a machine whose `lastError` is `resume_failed` or `image_missing` from after its last `readyAt` says that it could not resume its saved memory and started fresh from its disk: the CLI in one line on stderr, never on stdout or in `--json`, and a tool in `next` beside its result.
- If the client disconnects, its token ends, or `hostboxd` restarts, the command's process group is killed. A command that a restart finds saved in a memory image is killed when its machine resumes, before the machine is `running`, and its record stays open until then.
- A command that must outlive the connection runs as a background job. See [the CLI](/hostbox/spec/api/#jobs).

With `Accept: text/event-stream` the output is streamed:

```
event: stdout
data: {"data":"hello\n"}

event: exit
data: {"id":"ex_01jc...","exitCode":0,"signal":null,"timedOut":false,"oomKilled":false,"durationMs":41}
```

Events are `stdout`, `stderr`, one final `exit` or `error` (an error body), and a `: ping` comment every 15 seconds while the command is quiet. Streamed output has no cap. Errors found before the command starts are plain JSON responses.

At most 8 requests run at once per machine and 32 on the host, counting exec, file, and desktop requests. More get `429 concurrency_limit`. Both numbers are guesses until the load tests replace them.

### Files

| Route | Does |
|---|---|
| `GET /v1/machines/{id}/files?path=/data/home` | A directory listing (at most 5000 entries) or a text file (at most 256 KiB): `{ "path", "type": "dir" or "file", "size", "mode", "modTime", "entries": [...], "content" }` |
| `PUT /v1/machines/{id}/files?path=&parents=true&mode=0644` | Write the request body to a file, as the `agent` user. At most 1 GiB. Written to a temporary name and renamed. `201` with `{ "path", "size" }` |
| `GET /v1/machines/{id}/files/content?path=` | The file's raw bytes |

Paths are absolute and at most 4096 bytes. `path` defaults to `/data/home` on the listing. File routes read and write as `agent`, inside the guest, so they reach what an exec could reach and nothing more. No path is resolved on the host, and a symlink out of `/data` leads to the guest's own files.

- An entry is `{ "path", "type", "size", "mode", "modTime" }`, read without following a link. Its `type` is `dir`, `file`, or `other`. `mode` is octal text such as `0644`.
- `entries` is `null` for a file. `content` is `null` for a directory, for a file over 256 KiB, and for one that is not UTF-8. `/files/content` has those bytes.
- A listing over 5000 entries, or over 1 MiB, is cut. Nothing in the answer says so.
- `mode` on a write defaults to `0644`. A write replaces a symlink at `path` and does not follow it. A place `agent` cannot write, such as the read-only root, is `400 bad_request`.
- `/files/content` declares the file's size when it was opened, in `Content-Length`, and stops there. A file that shrinks under the read ends the connection early, so a client sees a broken body and not a short file. It runs for at most an hour.
- If a write fails or the client leaves before the rename is sent, the temporary name is removed and the file stays as it was. A crash of `hostboxd` during a write leaves one `.hostbox-<id>` file beside the target.
- Once the rename is sent, a lost reply, a timeout, or a killed helper is `503 host_unavailable`, not retryable. The file is the old one or the new one, never half, and only reading it says which.

### Leases

| Route | Does |
|---|---|
| `PUT /v1/machines/{id}/activity-leases/{leaseId}` | Body `{ "ttlSeconds": 300 }`, 30 to 3600. Keeps the machine from counting as idle until the lease ends. The same call renews it. `200` with `{ "leaseId", "expiresAt" }` |
| `DELETE /v1/machines/{id}/activity-leases/{leaseId}` | Releases it. `204` |

`leaseId` is the caller's choice: 1 to 64 of `[A-Za-z0-9_.-]`. `ttlSeconds` defaults to 300. A machine has at most 128 leases. A stop, suspend, or delete removes them all, whoever asked for it. A hold needs a machine that is `creating`, `starting`, `running`, or `resuming`, and otherwise answers `409 machine_not_running`. Releasing a lease that is not there is still `204`.

### Snapshots

| Route | Key | Does |
|---|---|---|
| `POST /v1/machines/{id}/snapshots` | yes | Body `{ "name": "acme-deps" }`. `202` with a `snapshot` operation |
| `GET /v1/snapshots` | | `{ "snapshots": [...] }` |
| `GET /v1/snapshots/{id}` | | One snapshot, by id or name |
| `DELETE /v1/snapshots/{id}` | yes | Needs `X-Confirm-Delete`. `200` with `{ "deleted": true }`. Machines made from it are not affected. `409 operation_conflict`, retryable, while it is `saving` or a machine in `creating` is made from it |

### Desktop

[Desktop](/hostbox/spec/desktop/) explains the behavior. The routes:

| Route | Does |
|---|---|
| `POST /v1/machines/{id}/desktop` | Body `{ "action", "width", "height", "reason", "waitSeconds", "seen" }`. `action` is `status` (default), `start`, `stop`, `takeover`, `handback`, `request_human`, or `clear_request`. `waitSeconds`, 0 (default) to 60, goes with `status` alone and waits for a person, as [desktop](/hostbox/spec/desktop/#asking-for-a-person) says. `seen`, which goes with `waitSeconds` alone, is the desktop object the caller last read, and the wait answers once its `controller`, `controllerSince`, `yours`, or `humanRequested` differs, as [the viewer](/hostbox/spec/desktop/#control-from-the-viewer) does. Answers the desktop object |
| `GET /v1/machines/{id}/desktop/screenshot` | `image/png` of the screen. `409 control_held` while a person holds control |
| `POST /v1/machines/{id}/desktop/actions` | One agent input action. `409 control_held` while a person holds control |
| `POST /v1/machines/{id}/desktop/view` | No body. Answers `{ "url", "expiresAt" }`: a [link to watch](/hostbox/spec/desktop/#a-link-to-watch) the screen, `http://` for a loopback name and `https://` for any other, on the name and port the request named in its `Host`, with a one-use code in the fragment that lasts 300 seconds. A token of scope `own` or `all` may ask for one for a machine it reads. `409 machine_not_running` unless the machine runs, and `409 unsupported_on_runtime` for a template with no desktop |
| `GET /v1/machines/{id}/browser/snapshot` | `{ "url", "title", "snapshot", "tabs" }` of the browser's page, each tab `{ "id", "url", "title", "current" }`, as [desktop](/hostbox/spec/desktop/#the-browser-by-reference) says. `409 control_held` while a person holds control |
| `POST /v1/machines/{id}/browser/actions` | Body `{ "type": "click", "ref": "e3" }` clicks the node `ref` names, `{ "type": "type", "ref", "text" }` types `text` into it, `{ "type": "press", "key": "Enter" }` presses a key on the focused node, `{ "type": "navigate", "url" }` opens `url` in the current tab and answers `{ "url", "title", "loading" }`, and `{ "type": "tab", "tab": "t2", "action": "select" }` makes that tab current, or with `"close"` closes it, and answers `{ "tabs" }` as the snapshot's. The others answer `{ "ok": true }`. `409 control_held` while a person holds control |
| `POST /v1/machines/{id}/access` | Body `{ "purpose": "vnc", "viewOnly": true }`, or `{ "purpose": "port", "port": 8000 }` for [a port](/hostbox/spec/api/#ports). `viewOnly` defaults to `true`. Answers `{ "ticket", "expiresAt", "url" }`, where `url` is the path of the WebSocket. The ticket lasts 60 seconds, works once, and remembers the session that asked for it: a dashboard sign-in is a session, and the owner token is one session of its own. A connection made with a `viewOnly: false` ticket may send input while that session holds control. Only the owner and a [watch link](/hostbox/spec/desktop/#a-link-to-watch)'s session get a ticket, the link's only for its machine's screen and not while another session holds control (`409 control_held`). `409 machine_not_running` unless the machine is running, and a `vnc` ticket `409 unsupported_on_runtime` for a machine whose template has no desktop |
| `GET /v1/machines/{id}/vnc` | A WebSocket that carries the RFB stream. Offer the subprotocols `hostbox-vnc.v1` and `hostbox-ticket.<ticket>`. A ticket that is unknown, used, expired, or for another machine or a port is `401 invalid_ticket`. `409 desktop_not_running` while the machine runs no screen. An open viewer touches `lastActivityAt` when it opens, every 30 seconds, and when it closes |

Desktop object:

```json
{ "running": true, "width": 1280, "height": 800, "controller": "agent", "controllerSince": "2026-11-20T12:00:09Z",
  "yours": false, "viewers": 1, "humanRequested": null }
```

`humanRequested` is `null` or `{ "reason", "at" }`. A desktop that is not running answers `running: false` with `width`, `height`, `controllerSince`, and `humanRequested` null. `running`, `width`, and `height` are read from the guest on every request, so they are true after a restart of `hostboxd`; a status that waited answers with the last look's, as [desktop](/hostbox/spec/desktop/) says.

`width` is 320 to 3840 and `height` 240 to 2160, 1280 and 800 by default, and only `start` reads them. A `start` while a screen runs answers that screen and starts nothing but a browser that has ended ([desktop](/hostbox/spec/desktop/#the-browser-by-reference)). `takeover` and `handback` come from a person: the owner token or a dashboard session, each its own session, while an agent token gets `403 permission_denied`. `request_human` needs `reason`. Those four answer `409 desktop_not_running` while no screen runs. A `takeover` whose end of the agent's input the guest does not confirm answers `503 host_unavailable`, retryable ([desktop](/hostbox/spec/desktop/#who-holds-control)). `yours` is true when the caller's session holds control, and `viewers` counts the open viewer connections. A `start`, `stop`, or screenshot that the guest's script refuses is `409 operation_conflict`, not retryable, and the log has what the script said. A failed or malformed status read is `503 host_unavailable`. Every desktop request needs a running machine, counts toward the exec limits, and touches `lastActivityAt`.

Action body: `{ "type": "click", "x": 640, "y": 400, "button": "left", "double": false }`. `type` is one of `click`, `move`, `drag` (`path`: a list of `[x, y]`), `scroll` (`direction`, `amount`), `type` (`text`), `key` (`keys`: a list such as `["ctrl", "l"]`), or `open` (`url`). The answer is `{ "ok": true }`. `drag` and `open` answer `400 feature_disabled` for now. A field the type needs and lacks is `400 bad_request`. `scroll` turns the wheel `amount` notches, 1 to 50, where the pointer is. `text` is at most 2000 characters, and `keys` at most 8 key names that `xdotool` knows. An action the guest's `xdotool` refuses is `409 operation_conflict`.

`ref` matches `e` and 1 to 6 digits, `tab` `t` and 1 to 6 digits, `action` is `select` or `close`, `text` is 1 to 2000 characters, `url` an address [desktop](/hostbox/spec/desktop/#the-browser-by-reference) allows, and `key` is one [desktop](/hostbox/spec/desktop/#the-browser-by-reference) names. A field the type does not take, or one it needs and lacks, is `400 bad_request`. A `ref` that names nothing on the page now, or a `tab` that names no open tab, is `409 operation_conflict`, not retryable, and so is a template whose `hostbox-desktop` serves no such browser command, whose message says to build `desktop` again. A call that fails after the kernel killed a process in the machine for want of memory since the browser's last good answer is `409 operation_conflict`, not retryable, whose message says how many, the machine's `memMiB`, and to close tabs with `browser_tab`, a crashed one before its page is opened again, or make a machine with more memory, and `hostboxd` logs a line with the machine and the count. A call to a tab whose page crashed, with no such kill, is the same refusal, whose message says to close the tab with `browser_tab` and then open its page again: a crashed tab does not navigate. A call that finds the browser ended, killed by the kernel or closed, is the same refusal, whose message says the browser has ended and that `desktop_start` starts it again with the tabs it last wrote, and, when the broker counted kills for want of memory since its last good answer, how many and the machine's `memMiB`, with the same log line; the tool's `next` is to call `desktop_start`, then the tool again. A call the guest does not answer within 30 seconds, as a machine just resumed on a loaded host may not, is `409 operation_conflict` whose message says so: a snapshot's is retryable, and its `next` is to call it again; an action's is not, since it may have acted, and its `next` is to call `browser_snapshot` to see whether it did, then the tool again if it did not. A snapshot over 320 KiB, or it or a navigation's or tab action's answer of another shape, is `503 host_unavailable`, not retryable. Both routes answer `409 desktop_not_running` while no screen runs, and count and touch as the desktop routes do.

### Ports

A listener on a guest's loopback reaches the owner's computer through `hostboxd`, and through nothing on the host: no instance publishes a port (rule I16).

| Route | Does |
|---|---|
| `GET /v1/machines/{id}/ports/{port}` | A WebSocket that carries the TCP stream to `port` on the guest's loopback, as binary messages. Offer the subprotocols `hostbox-port.v1` and `hostbox-ticket.<ticket>`, with a ticket from `POST /v1/machines/{id}/access` with `purpose: "port"` and this `port`. A ticket that is unknown, used, expired, or for another machine or port is `401 invalid_ticket`, and the ticket is the only credential. When either end closes, the other is closed |

`port` is 1 to 65535. Nothing listening on it is a connection the guest closes at once.

### Secrets

| Route | Does |
|---|---|
| `PUT /v1/secrets/{name}` | Body `{ "value", "delivery": "proxy", "hosts": ["api.anthropic.com"], "header": "Authorization", "format": "Bearer {value}" }`. `201` or `200` with the metadata. The value is never returned |
| `GET /v1/secrets` | Metadata only: `name`, `delivery`, `hosts`, `header`, `version`, `updatedAt` |
| `DELETE /v1/secrets/{name}` | Removes it and answers `{ "deleted": true }`. Machines that select it lose it at their next start |

`name` matches `^[A-Za-z_][A-Za-z0-9_]{0,127}$`. `delivery` accepts only `proxy` in v1, and is its default. `env` answers `400 feature_disabled`. `hosts` is 1 to 32 exact hostnames. A wildcard is refused. `header` is 1 to 64 of `A-Za-z0-9-`, default `Authorization`. `format` holds `{value}`, default `Bearer {value}`. `value` and `format` are printable ASCII and tabs, as a header value holds them, so a stored secret can always be delivered. Only the owner token sets a secret. Of the agent tokens, only scope `all` lists or deletes one.

### Runs

| Route | Key | Does |
|---|---|---|
| `POST /v1/runs` | yes | Start a batch. `202` with the batch |
| `GET /v1/runs/{id}` | | The batch, with each run's state and result, without its output |
| `DELETE /v1/runs/{id}` | | Cancel the batch. `202` with the batch |
| `GET /v1/runs/{id}/events` | | Server-sent events: each run's end, then the batch's |

A batch hands hostbox one command to run many times, each run in a fresh machine. The owner and tokens of scope `own` and `all` send one, and a `machine` token is refused. A token's batch is its own: each run calls as that token, its machines are the token's, and `own` reads and cancels only the batches it sent. A token of scope `own` whose `maxMachines` it already holds is refused `429 quota_exceeded`, and otherwise its batch has at most `maxMachines` less the machines it held at the batch's start under way at once, and at least one. When the token is revoked, expires, or is removed, its batch stops as a cancel stops it, and each run that had not finished its command, a queued one, one whose create waits for room, or a running one, is `failed` with `permission_denied`. The machines its runs made are deleted, as the owner. The body takes `templateId`, `vcpus`, `memMiB`, `persistentDiskGiB`, `priority`, and `egress` as create does, each one it leaves out taking create's default, so a batch that names no `persistentDiskGiB` gives each run the default its own create finds, and runs of one batch can get different sizes where disks are limited, `cmd`, `argv`, `cwd`, `envs`, `stdin`, and `timeoutSeconds` as exec does, and `inputs`, required: 1 to 1000 objects, one per run, each set for that run's command after `envs` and checked as `envs` is, and `files` and `outputs`, below. A template the host lacks is `404 not_found`, and nothing is made. Each run makes the calls a client makes: a create with the `Idempotency-Key` `<batch id>/<index>`, a wait for its operation, a write of each of `files`, one exec, a read of each of `outputs`, and a delete, which it waits out. Those keys are remembered apart from every client's, so a client's request under the same key is never the run's. The create's `metadata` `run` is that key, for a person to read: hostbox never chooses a machine by it. A batch has at most as many runs under way as the pool has slots. Their creates go in the order of `inputs`, and the pool's queue orders them against other machines by `priority`, then age.

```json
{ "id": "bt_01jc...", "state": "running", "tokenId": null, "createdAt": "...", "cancelledAt": null,
  "counts": { "queued": 994, "running": 4, "exited": 1, "failed": 1, "cancelled": 0 },
  "runs": [{ "index": 0, "state": "exited", "machineId": "m_01jc...", "exitCode": 0, "signal": null, "timedOut": false, "oomKilled": false,
             "truncated": false, "durationMs": 41, "error": null, "startedAt": "...", "endedAt": "..." }] }
```

- `files`, at most 32, are put in each run's machine before its command, in order, each with `PUT /v1/machines/{id}/files` as the run's caller, with `parents` and its `mode` (default `0644`). Each is `{ "path", "content", "base64", "mode" }`: `path` as the file routes take it, and `content` the file's text, or with `base64` true its bytes in base64. The body's 1 MiB bounds them together, refused `413 too_large` as any other body, and a path, mode, or base64 that is not one is `400 bad_request` before anything is made. A write refused, such as a path `agent` cannot write, fails the run with that refusal, and its command does not run.
- `outputs`, at most 8 absolute paths, are read after each run's command, each with `GET /v1/machines/{id}/files/content`, and the run's `files` holds one entry per path, in order: `{ "path", "size", "base64", "truncated", "content", "error" }`. `content` is the file's first 64 KiB, as UTF-8 text, less a character the cut splits, or in base64 when they are not text, which `base64` says, `size` is the whole file's, and `truncated` says when it was cut. A path the read refuses is a result and not the run's failure: `size` and `content` are `null` and `error` is the refusal, `not_found` for no file `agent` can read and `not_a_file` for a directory, and a file that shrank as it was read is `host_unavailable`, never a short file. A run with no `outputs` has `files` `[]`, and one that did not finish its command and its reads, `null`.
- `GET /v1/runs/{id}?output=1` answers the same batch, with its `runs` a page that holds each run's `stdout`, `stderr`, and `files`: the runs whose `index` is above `after` (-1 to 999, default -1), at most `limit` of them (1 to 100, default 100), and none past the first whose results before it hold 8 MiB, so a page holds at most 8 MiB and one run, which is at most 128 KiB of output and 512 KiB of files, base64 aside. The next page's `after` is the last run's `index`. A batch holds its body, at most 1 MiB, and its runs' results in the database, and `hostboxd` holds in memory at most a page and, for each run under way, its file's first 64 KiB.
- A batch is `running` until every run has ended, then `ended`. A run is `queued`, then `running` from its create until its machine is gone, then `exited` when its command ran to the end, whatever the exit code, a command past `timeoutSeconds` included, or `failed` with `error`, `{ "code", "message" }`: the create's or the exec's refusal, or the create operation's error. `stdout` and `stderr` keep their first 64 KiB each, and `truncated` says when either was cut. `durationMs` is the command's, and `machineId` is set by the commit that accepts the create. Times have milliseconds.
- A cancel sets `cancelledAt`, once. Queued runs are `cancelled` at once. Each running command is killed as an exec whose client leaves, a run whose create still waits for room stops waiting, and each such run is `cancelled` once its machine is gone. A cancel ends `cancelled` every run that had not finished its command and the reads of its `outputs`, with `files` `null`, so no file of a cut run comes back as whole: a run that had finished both keeps its result and its state, though its machine is still being deleted. A cancel stops hostbox admitting a run's command from the moment it commits; a command admitted just before it can still reach the machine after the cancel answers, and is then killed with its machine, its run `cancelled`. A cancel again answers the same, and a batch that ended stays as it was.
- A run deletes only the machine its own create made, named by its `machineId`. A delete refused, or not ended, within 120 seconds is given up: the run is `failed`, its `error` names the machine and why, `hostboxd` logs it, and the machine is left to the reaper's rules like any other.
- `GET /v1/runs/{id}/events` sends one event per run that has ended, in the order they ended: `id` is the run's place in that order, 1 for the first to end, `event` is `run`, and `data` is the run as `GET` gives it, without its output. Once every run has ended it sends one event `ended`, with no `id`, whose `data` is the batch without `runs`, and closes. The commit that ends a run gives it its place, one past the batch's last, and the batch's ends commit one at a time, so the places are 1, 2, 3 with none skipped or repeated, and a run that ended later never takes a place before one already sent. `Last-Event-ID`, 0 to 1000, resumes after that place, so a client that reconnects with the last `id` it read gets each end once. A client that connects after the batch ended gets every end, then `ended`. The commit that moves a run wakes the stream, and a `: ping` comment comes each second nothing moves. Who reads it is who reads the batch, and a token that ends ends its stream.
- When `hostboxd` starts, each batch goes on: a run that was `running` is `failed` with `host_unavailable`, its machine is deleted, and its command is not run again.

### Audit

The trail answers what a token did, as rows of `audit` ([domain](/hostbox/spec/domain/#other-tables)). One entry is one request by a token with an id, an agent token or a token of scope `owner`, that wrote, by any method but `GET` and `HEAD`, or that was refused, answering 400 or above, whatever its method. A read that succeeded changes nothing and is no entry, so polls and streams do not drown the trail. `POST /mcp` is no entry: each tool calls hostboxd's own routes on the caller's token, and those calls are. Each create, file write, exec, file read, and delete a token's [batch](/hostbox/spec/api/#runs) makes is noted under that token, as the same request sent by it would be, the deletes it makes as the owner included, and each comes after the `POST /v1/runs` that made the batch: the batch begins its work once that entry is noted. A request with no good token has no id, and the journal's line covers it ([security](/hostbox/spec/security/#agent-tokens)). The owner token and the dashboard's session are the owner, who reads the trail, and make no entries. What an entry never holds is in [security](/hostbox/spec/security/#what-hostbox-records), and how long it is kept in [retention](/hostbox/spec/ops/#retention-of-audit).

| Route | Does |
|---|---|
| `GET /v1/audit` | `{ "entries": [...], "nextCursor" }`, newest first, as [lists](/hostbox/spec/api/#lists) page. `?token=REF` answers one token's entries, REF matching the id or the name it had when it asked, so a revoked token's trail is found by either. `?since=` and `?until=` are RFC 3339 times, and an entry at `since` is in and one at `until` is out. `limit` is 1 to 200, default 50. The owner token, a token of scope `owner`, the dashboard's cookie, and a token of scope `all` read it. Scope `all` reads only the entries of tokens of scope `own`, `machine`, and `all`. An entry `hostboxd` holds unwritten is listed with the rest, with the `seq` it was given when it came, which it keeps when written, so a read makes no commit and waits for none, and a cursor pages held and written entries alike. An entry [lost](/hostbox/spec/ops/#retention-of-audit) before it was written leaves a gap in `seq`; one held when `hostboxd` stops without writing it leaves its `seq` to the next |

An entry:

```json
{
  "seq": 412, "at": "2026-12-08T10:15:02Z",
  "tokenId": "tok_01jc3v8q2r5t7w9y0b2d4f6h8k", "tokenName": "ci", "scope": "own",
  "call": "POST /v1/machines/{id}/exec", "machineId": "m_01jc3v8q2r5t7w9y0b2d4f6h8k",
  "status": 200, "code": null, "command": "echo hello"
}
```

`call` is the method and the route's path pattern, never the path, or the method and `?` for a path no route serves. `machineId` is the machine the request named, by its id when hostboxd found it and as given when it did not, or the one a create made, also when a retry with the same `Idempotency-Key` is answered from the first, and null for a route of no machine. `code` is the error code of a refusal hostbox wrote, and null otherwise. `command` is an exec's command line, as `execs` keeps it, cut at 4096 bytes, and null for any other route. An exec that runs answers 200 when it starts, so its exit code is in the exec's result and not the trail. Each field an entry keeps from a request is bounded before hostboxd holds it: a machine as given is cut at 63 characters, the longest a machine's name can be, an id being 28; the method at 16 characters, and the path pattern is one of hostboxd's routes; the token's name at 63 characters, the longest a token's name can be; `code` is one of the [registry](/hostbox/spec/api/#errors)'s. A row so takes at most about 4,740 bytes ([retention](/hostbox/spec/ops/#retention-of-audit)).

## The SDKs

`sdk/python` is `hostbox-sdk`, imported as `hostbox_sdk`, on `httpx` alone. `sdk/typescript` is `hostbox-sdk` for Node 20 and newer, an ES module with its types, on the platform's `fetch` alone, and nothing publishes it to a registry. Each is a client of the HTTP contract on this page and nothing more: it imports nothing of `hostbox`, which imports nothing of it, and knows no field, state, or code this page lacks. Both follow these rules, each with its own language's names:

- It reads the address from `HOSTBOX_URL`, default `http://127.0.0.1:8817`, and the token from `HOSTBOX_TOKEN`, and never the config directory, a saved host, or the keychain.
- A call that starts an operation sends an `Idempotency-Key`, its own unless given one, sends it again under that key when an answer is lost, and returns when the operation ends. A machine a create returns is ready. A failed operation raises its `error`.
- It sends a request again only where that cannot act twice: a `GET`, a request with a key, a connection never made, or a refusal with `retryable: true`.
- An exec answers the exit code, the output, and `truncated`. A streamed exec yields the output as it comes, then the exit. A stream that ends before its `exit` raises `host_unavailable`, not retryable, and is not sent again, because the command may have run.
- A refusal or a failed operation raises a `HostboxError` with the error's fields, `code`, `retryable`, and the request id among them. Each code in [the HTTP list](/hostbox/spec/api/#http-error-codes) and [the operation list](/hostbox/spec/api/#operation-error-codes) raises an exception of its own, and a gate test fails when a code has none.
- Its tests drive the real API app on the `fake` runtime in the gate, and the example in its README is one of them. The TypeScript tests run under `node` 20 or newer, and the gate prints why it skipped them when there is none.

Each has create, get, list, start, stop, suspend, resume, delete, exec and its stream, file reads and writes, snapshots, and fork.

## CLI

`hostbox` is one command. `hostbox up` listens on port 8817, or on `HOSTBOX_PORT` when it is set, where 0 lets the system pick one. It reads the server from `HOSTBOX_URL`, and to a loopback URL it sends `Host: 127.0.0.1:<port>`, the port in that URL, which the [`Host` check](/hostbox/spec/security/#reaching-the-api) allows only if `hostboxd` serves on it. It reads the token from `HOSTBOX_TOKEN`, without the space around it, and reads a local owner token only for a [verified daemon](/hostbox/reference/configuration/#client), from `token` in the config directory: `~/.hostbox`, or `/etc/hostbox` on a Linux install ([hosts](/hostbox/spec/hosts/#what-the-installer-generates)). A token it needs and may not read is `permission_denied` and exit code 3, and so is a `hostbox down` that may not read the pid file. Before signalling a local daemon, `hostbox down` checks the selected host and URL and rechecks the PID, lock inode, lock timestamp and address. It refuses a changed or unverifiable identity even with `--keep`. Without a lock it sends no signal. It checks a loopback `HOSTBOX_URL` or, if unset, `http://127.0.0.1:8817` without credentials. It refuses a nonlocal address and reports an error if the daemon answers without a lock. With `--host NAME`, or `HOSTBOX_HOST`, it reads both from `~/.hostbox/hosts/NAME.toml`, which `hostbox connect` wrote, and opens an SSH tunnel first if that host needs one. Without either, and with neither `HOSTBOX_URL` nor `HOSTBOX_TOKEN` set, it uses the default host: the only saved one, or of several the one `~/.hostbox/hosts/.default` names, which `hostbox connect` writes for the host it saved and `hostbox hosts use` for the one picked. For a saved whole host (`scope = "host"`) without SSH or Lima, ordinary CLI commands use the readable local owner token only when `HOSTBOX_TOKEN` is unset and the saved loopback address matches the verified daemon's port. The client checks the live PID lock, the recorded numeric loopback URL and the [configuration binding](/hostbox/reference/configuration/#client). It rechecks daemon identity after reading the owner token. A matching `localhost` alias uses that numeric address. A different port, a machine-scoped entry, an entry without a scope, or `hostbox mcp` keeps the saved agent token unless explicitly overridden. A scope refusal is `permission_denied` with a hint to ask the host owner. With no saved host, no `HOSTBOX_URL`, and no `HOSTBOX_TOKEN`, the client checks the address in `hostboxd.url` in the run directory and verifies the live daemon lock before sending the local owner token. If no endpoint can be verified, an ordinary client may fall back to `http://127.0.0.1:8817` without the owner token. `connect local` requires verification and refuses this fallback. An `invalid_key` there names the address and says to run `hostbox connect`. With no saved host, a server it cannot reach is exit code 75 with a line saying to run `hostbox connect`. `token create`, `token ls`, and `token revoke` need the owner token, which stays on the host: with a host saved by `ssh://` they run on the host over SSH, with the Mac's `local`, which records `lima = "hostbox"`, they run in that virtual machine with `limactl shell`, and with one saved by `https://` they say to run them there ([security](/hostbox/spec/security/#reaching-the-api)). A host saved with `hostbox connect --owner` records `owner = "KIND:NAME"`, where its owner credential is kept, and every command but `hostbox mcp` calls the API with that credential instead of the saved agent token, `token create --owner` going over SSH, and a command that makes something, `create`, `fork`, `snapshot save`, `run`, and `bench`, sending the agent token first and the credential only when the host answers it `permission_denied`, `not_found`, or a `quota_exceeded` with no retry, with one line on stderr saying what it made was made as the owner and the computer's agent will not see it, sending it only to the address kept with it and refusing with `bad_request` when the file names another address or install id. When it is missing, refused, or barred, the token and secrets verbs fall back to SSH, and every other command but those that make something to the saved agent token, with one line on stderr saying why and how to pair one again ([security](/hostbox/spec/security/#the-owners-own-computer)). A Mac's `local` instead renews a credential within 30 days of its end, or refused while its virtual machine runs, through `limactl shell`, keeping the agent token and revoking the old one, and a host saved by `ssh://` never does. `hostbox hosts rm NAME` removes a saved host, and revokes and forgets its owner credential. When that revoke fails it keeps both and exits non-zero, unless given `--force`. `hostbox token revoke` with that credential's own name or id ends it and forgets it the same way, and keeps the saved host, also when it went over SSH. Connecting again under the same name revokes the credential it replaces at the address kept with it, and one it cannot revoke stays in the file as `owner_left = ["KIND:NAME", …]` until a later connect or `hosts rm` ends it. `hostbox token create NAME --owner` without `--json` is `bad_request`. An agent token in `HOSTBOX_TOKEN` takes the place of the saved token there, and of the owner credential, which no command then reads. `secrets set`, `secrets ls`, and `secrets rm` run on the host the same two ways, with `--host=.`, or for `set` `--on=.`, so the command there goes to that host's own `hostboxd` and to no host saved on it. `set` reads the value on the client, from stdin or a hidden prompt, and sends it on the session's stdin, never on a command line or in the environment. Where sudo there asks for a password, the client asks for it on its terminal and sends it as the first line, which the host passes to `sudo -S -v` before the command reads the rest, so a wrong password ends the session before the value is read. With one saved by `https://` they call the API with the saved token. With `HOSTBOX_TOKEN` set and neither `HOSTBOX_HOST` nor `HOSTBOX_URL`, the token goes to `http://127.0.0.1:8817` only when no host is the default or the default is at that address, as on the host itself or with the Mac's `local`. Otherwise the command is `bad_request`, before any request, with one line naming `HOSTBOX_HOST`, so a token never goes to a server the owner did not name. An empty `HOSTBOX_HOST` is the same as an unset one. `up`, `down`, `connect`, `host`, `doctor`, and `template` act on this machine: they take no `--host`, and read the token only if they call the local `hostboxd`. They normally ignore `HOSTBOX_HOST`, with exceptions for [Mac VM commands](/hostbox/spec/hosts/#on-a-mac), `down` and `connect local`. The latter ignores the saved default and refuses a nonempty `HOSTBOX_HOST` other than `local` or a conflicting `HOSTBOX_URL` before pairing. An inherited URL must match the verified local endpoint or the Mac VM's current Lima loopback TCP forward. With `HOSTBOX_HOST=local`, any saved `local` alias must match. On the Mac VM pairing path, the CLI also checks the saved channel and address against the VM configuration. Every command takes `--json`.

```
hostbox connect ssh://USER@ADDR [--owner] | https://NAME [--pair CODE] | local [--name N] [--machine M]
                                                pair with a host and save an agent token; prints the MCP entry
hostbox connect [TARGET] --add-to CLIENTS | --remove-from CLIENTS [--name N] [--replace] [--dry-run]
                                                  add that entry to the MCP clients here, or take it out
hostbox connect --check                           which host each client's hostbox runs for; does it answer
hostbox hosts ls                                  the saved hosts; * marks the default
hostbox hosts use NAME                            make a saved host the default
hostbox hosts rm NAME [--force]                   forget a saved host; revoke its owner credential
hostbox pair                                      on the host: print a one-use pairing code
hostbox token create NAME [--machine M | --all | --owner] [--max-machines N] [--expires 90d|never]
                                                make an agent token; prints it once, with the MCP address
hostbox token ls [--made-by NAME|ID]              agent tokens: scope, last used, expiry, machines, maker
hostbox token revoke NAME [--stop]                end a token now; --stop also stops its machines
hostbox token revoke --made-by NAME|ID [--yes]    end every live token that owner credential made
hostbox token rotate-owner                        on the host, as root: a new owner token; ends every session
hostbox open                                      open the dashboard in a browser, signed in; for an ssh:// host, serve it here until Ctrl-C
hostbox doctor [--isolation]                      probe this host and the MCP clients here; with --isolation, run the contained attack tests
hostbox --version                                 print the client's version
hostbox host install|upgrade|uninstall|status|resize|expose
                                                manage a Linux install; see the hosts page
hostbox bench <scenario> [--runs N] [--samples N] [--runtime docker|fake] [--out FILE]
                                                measure; see the performance page
hostbox bench compare --base DIR [--rounds N]     a checkout against this one, in alternating rounds
hostbox bench ceilings                            fail on a p95 over the regression gate's ceilings
hostbox bench table                               rewrite the table in docs/perf/README.md

hostbox up [--runtime docker|fake|firecracker] [--detach]     start hostboxd; without --detach it runs in the foreground
hostbox down [--keep]                             stop hostboxd; stops every machine first unless --keep
hostbox status                                    host, runtime, pool, and whether hostboxd is up

hostbox create [--name N] [--template T] [--snapshot S] [--vcpus N] [--mem-mib M] [--disk-gib G]
             [--stopped] [--interactive] [--idle stop|suspend|none] [--idle-after 30m]
             [--max-run MIN] [--start-on-boot] [--delete-after 2h] [--egress none|allowlist] [--allow HOST ...]
             [--secret NAME ...] [--env K=V ...] [--meta K=V ...] [--fail-fast] [--no-wait]
                                                says on stderr when a disk given no --disk-gib got under 5 GiB
hostbox ls [--meta K=V ...] [--state S]          with an own token, says it lists only that token's machines
hostbox get <machine>
hostbox start|stop|suspend|resume <machine> [--no-wait]
hostbox rm <machine>... [--yes]                   asks on stderr, once for all of them; --yes is required off a terminal;
                                                with several, an unknown one leaves them all
                                                deletes each resolved id once. Multi-delete --json returns an array
                                                in order, ending at the first deletion error with {id, error}
hostbox set <machine> [--name N] [--interactive|--batch] [--idle ...] [--idle-after ...] [--max-run ...]
                    [--start-on-boot|--no-start-on-boot] [--delete-after ...] [--meta K=V ...]
                    [--allow HOST ...] [--disallow HOST ...]
                                                add or take out egress hosts; waits for update_egress

hostbox exec <machine> [--cwd D] [--env K=V ...] [--timeout S] [--stdin] [--stream] [--raw] -- <cmd...>
                                                one argument is a shell string; several are an exact argv
hostbox run [--template T | --snapshot S] [--timeout 60s] [--keep] [--raw] -- <cmd...>
                                                create, exec, delete; the machine gets a delete deadline
hostbox files <machine> [PATH] [--raw]
hostbox push <machine> LOCAL [REMOTE]
hostbox pull <machine> REMOTE [LOCAL]
hostbox logs <machine> [--tail N] [-f]            the last 20 operations. Process 1's output needs a route and a runtime method this spec lacks
hostbox metrics <machine> [--since 1h]
hostbox egress <machine>                          the last 100 connections through the egress proxy, or why there are none

hostbox snapshot save <machine> --name N
hostbox snapshot ls
hostbox snapshot rm <snapshot> [--yes]
hostbox fork <machine> --name N                   snapshot, create from it, delete the snapshot

hostbox jobs start <machine> [--cwd D] [--env K=V ...] -- <cmd...>
hostbox jobs ls <machine>
hostbox jobs logs <machine> <job> [-f] [--raw]
hostbox jobs wait <machine> <job> [--timeout D]
hostbox jobs kill <machine> <job> [--signal SIG]
hostbox port <machine> <port> [--listen 127.0.0.1:PORT]
                                                serve a guest's port on this computer, by default at 127.0.0.1 and the same port

hostbox desktop start|stop|status <machine>
hostbox desktop open <machine> [--control]        open the viewer in the default browser, served as hostbox open serves the dashboard
hostbox desktop screenshot <machine> [-o FILE]    default <machine>.png
hostbox desktop handback <machine>

hostbox template ls                               id, version, size, minimum memory, and what names each version
hostbox template build <id> [--dockerfile PATH]   from hostbox's sources for <id>, the release's on an install,
                                                or the owner's Dockerfile at PATH;
                                                checked before it is a template, see the runtime page
hostbox template export <id> --agent FILE -o FILE  write an ext4 root filesystem with the agent in
hostbox template install <id>                     on a Linux install: fetch what the release carries built and verify; see the hosts page
hostbox secrets set NAME --host HOST ... [--header H] [--format F]    reads the value from stdin or a hidden prompt; HOSTBOX_HOST picks the host
hostbox secrets ls
hostbox secrets rm NAME [--yes]

hostbox pool                                      slots, queue, and invariant counters
hostbox audit [--token NAME|ID] [--since 1d] [--until D]  what tokens did, oldest first: time, token, call, machine, status
hostbox admin reap
hostbox admin drain [--resume]
hostbox admin gc [--disks] [--snapshots] [--templates] [--yes]  list orphans; with --yes, remove the kinds named
hostbox mcp [--machine NAME | --admin] [--host NAME]  stdio MCP server; every control is a tool, see MCP tools
```

Commands that change a machine wait for the operation unless `--no-wait` is given.

What a command reads from stdin, `exec --stdin`'s input, `secrets set`'s value, and a pairing code piped to `connect`, and every argument it sends, must be UTF-8 text. Otherwise the command is `bad_request` before the request that would carry it, however large the input, which is read in pieces and no further than the first byte that is not text or 1 MiB (`too_large`); the read of the host that picks whose credentials a command uses may come first, and for `exec --stdin` the line names `hostbox push`, which sends a file's bytes as they are. MCP's tools refuse a string that is not UTF-8, such as one holding a lone surrogate, the same way.

`hostbox set --allow` and `--disallow` read the machine, send its hosts with those added and taken out, `egress.mode` `allowlist`, and `If-Match` with the `revision` read, and read it again and send again, up to 5 times, while that is refused, so two owners adding hosts at once lose neither. They keep every rule of `PATCH`: 64 hosts, exact hostnames, a new `mode` only on a stopped machine, and no host beyond the template's list for an `own` token. A host the template's list names stays, and the command says so on stderr.

`hostbox ls` with a token whose list answer says `scope` `own` says so: one line, `This token lists only the machines it made:` and how to list every machine from where it ran, follows an empty list's text, or a list with rows on stderr. How is `hostbox connect ADDR --name NAME --owner` for a host saved by `ssh://`, `hostbox connect local --name NAME` for the Mac's `local`, with no sudo, and `sudo hostbox ls` on the host otherwise, or with `HOSTBOX_TOKEN` set a token of scope `all` in it. `--json` prints the list and `scope` and nothing on stderr. A host whose answer has no `scope` cannot say, so unless the client holds the owner token or the owner credential, which see every machine, an empty list from it adds that `hostbox host upgrade` there brings one that does, and a list with rows is followed by that line once on stderr, but not with `--json`.

A refusal names what the person typed, and what to run next. Where the API's message starts with a field, such as `memMiB` or `egress.hosts.1`, the CLI puts the flag there, and in place of a pattern it says the shape in words with an example. Where a command helps, a second line on stderr starts `next:` and names it: the listing for a name that is not there or is taken, or `hostbox stop` for a `suspend` the runtime lacks. Stop and removal hints keep the selected host and omit the command when the target cannot be repeated safely. When nothing answers, the hint names `hostbox hosts ls` to check the address, or `sudo hostbox host status` for the verified local installation. A stopped virtual machine has its own startup hint. The code and the ids stay on the first line, and `--json` prints the API's error body as it is.

A create, a start, a resume, or a `run` still in the queue after 2 seconds says once on stderr that there is no room yet and what the pool holds. Ctrl-C leaves the operation accepted.

### What reaches a terminal

Text from a guest can carry bytes that drive the owner's terminal, so the CLI replaces control characters with U+FFFD. A control character is U+0000 to U+001F and U+007F to U+009F.

- A name, a row, or an error is replaced everywhere, piped or not, and stays on its one line.
- A guest's own output is what `exec`, `run`, `jobs logs`, and `files` on a text file print. On a terminal it keeps its newlines and tabs and loses every other control character, so colours do not show and a carriage return cannot write over a line. `--raw` passes them on.
- That output goes to anything that is not a terminal byte for byte, each stream judged alone.
- `--json` changes nothing: JSON escapes every control character, and carries the text whole.

### Jobs

A job is a command that outlives the connection. It is a convention on top of exec. The server has no job routes.

`hostbox jobs start` runs `hostbox-job start <id> -- <cmd>` in the guest. The helper is in every template. It starts the command in its own session, sends stdout and stderr to `/data/.hostbox/jobs/<id>/log`, and writes the exit code to `/data/.hostbox/jobs/<id>/exit` when the command ends. An id runs once: starting it again changes nothing and answers its status, so a client can retry a start whose answer it lost. `jobs ls`, `logs`, `wait`, and `kill` read those files through exec, with the helper's `ls`, `status`, `logs`, and `kill`. A job's status is `running`, `exited(N)`, or `lost`. It is `lost` when its process is gone and no exit file exists, which is what a stop leaves behind. Every process of the job holds a lock on `/data/.hostbox/jobs/<id>/lock`, and that lock is the test for gone: a process id means nothing after a stop. `kill` signals the command's process group, so an ended job is left as it is and a killed one is `exited(128+N)`. `jobs logs` shows the last 200 lines. With `-f` it shows the whole log and then what comes, a line at a time, and a line of 1 MiB or more in pieces. It asks the helper for `logs <id> +<byte>`, which answers at most 768 KiB of the log from that byte on, counted from 1, in base64, so the answer fits under exec's 1 MiB cap and keeps its exact bytes. `jobs wait` and `jobs logs -f` exit 1 for a `lost` job, which has no code of its own.

A job does not keep a machine awake. `jobs wait` and `jobs logs -f` hold an activity lease while they run. A caller that does not watch the job holds a lease itself, or sets `--idle none`.

All the client's job logic is in `hostbox/client/jobs.py`. The CLI and the MCP server both call it.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success |
| 1 | Any other error |
| 2 | Usage: an unknown command or flag, a bad value, a missing argument |
| 3 | Auth: `401` or `403` |
| 4 | Not found: `404` |
| 5 | A limit: `429`, or `spec_not_allowed` |
| 6 | `doctor --isolation`: no row failed, and a row was not shown held |
| 75 | Retryable: an error with `retryable: true`, or a `5xx` |
| 124 | `exec`, `run`, or `jobs wait` timed out |
| 125 | `run` could not create, upload, or clean up |

`exec`, `run`, `jobs wait`, and `jobs logs -f` exit with the command's own code when it ran. With `--json`, a failure prints the error body on stdout and still exits non-zero.

## MCP tools

Every control over a computer is an MCP tool, so an agent can carry a piece of work from create to delete with no shell and no person. `hostbox mcp` is a stdio server and a thin layer over `hostbox/client`, like the CLI. A pull request that adds a route adds its tool in the same diff.

### The tools

`machine` is an id or a name. A tool that starts an operation waits for it, for `wait_seconds` (default 120, at most 600), and answers the machine. An exec, job, or file tool, `desktop_start`, `desktop_screenshot`, `desktop_action`, `desktop_view`, and the browser tools wait as long for a machine they wake, as [Exec](/hostbox/spec/api/#exec) says, and `wait_job` spends the same `wait_seconds` on the wake and on the job. If the operation is still running at the end of the wait, it answers the operation, and `get_operation` picks it up. The "Routes" column is what the tool calls. It is also what the gate reads.

| Tool | Routes | Arguments | Returns |
|---|---|---|---|
| `get_host` | `GET /v1/host` | | The host: runtime, capabilities, isolation, pool budget, limits, `draining` |
| `list_templates` | `GET /v1/templates` | | The templates on the host |
| `get_pool` | `GET /v1/pool` | | Slots, queue, orphans, disk |
| `wait_events` | `GET /v1/events/stream` | `after?`, `machine?`, `wait_seconds?` (default 25, at most 60) | `{ "events": [...], "last": 412 }`. Answers when an event after `after` arrives, or with no events at the end of the wait. With no `after` it waits from now. Pass `last` back as `after`: it can move with no events, past rows of other machines, or past rows retention removed, as the stream says |
| `list_operations` | `GET /v1/operations` | `machine?`, `state?`, `limit?`, `cursor?` | Operations, newest first |
| `get_operation` | `GET /v1/operations/{id}` | `operation`, `wait_seconds?` (at most 30) | One operation |
| `reap_now` | `POST /v1/admin/reap` | | The reaper's and the reconciler's report |
| `drain_host` | `GET /v1/host`, `POST /v1/admin/drain` | `confirm?`, `resume?` | The host, with `draining`. Stops every running machine. `confirm` must equal `hostname` from `get_host`, and `resume` needs none |
| `list_machines` | `GET /v1/machines` | `metadata?`, `state?`, `limit?`, `cursor?` | Machines and `nextCursor` |
| `get_machine` | `GET /v1/machines/{id}` | `machine` | One machine |
| `create_machine` | `POST /v1/machines` | The create body, `wait_seconds?` | The machine |
| `update_machine` | `PATCH /v1/machines/{id}` | `machine`, and the `PATCH` body | The machine |
| `start_machine` | `POST /v1/machines/{id}/start` | `machine`, `wait_seconds?` | The machine |
| `suspend_machine` | `POST /v1/machines/{id}/suspend` | `machine`, `wait_seconds?` | The machine. Refused with `unsupported_on_runtime` on Docker |
| `resume_machine` | `POST /v1/machines/{id}/resume` | `machine`, `wait_seconds?` | The machine |
| `stop_machine` | `POST /v1/machines/{id}/stop` | `machine`, `timeout_seconds?`, `wait_seconds?` | The machine |
| `delete_machine` | `DELETE /v1/machines/{id}` | `machine`, `confirm`, `wait_seconds?` | `{ "deleted": true }`. `confirm` must equal the id or the name |
| `fork_machine` | `POST /v1/machines/{id}/fork` | `machine`, `name`, `count?`, `wait_seconds?` | `{ "machines": [...], "copyOnWrite" }`. Each wait that runs out leaves that machine's operation in the list. Offered to `own` and `all` tokens, not to `--machine` |
| `get_machine_metrics` | `GET /v1/machines/{id}/metrics` | `machine`, `since?` | Memory, CPU, and disk samples |
| `get_machine_egress` | `GET /v1/machines/{id}/egress` | `machine` | The machine's last connections through the egress proxy: each host, port, result, and bytes each way. How an agent learns which host a refused install asked for |
| `exec` | `POST /v1/machines/{id}/exec` | `machine`, `cmd?`, `argv?`, `cwd?`, `envs?`, `stdin?`, `timeout_seconds?`, `wait_seconds?` | The exec result, with `stdout` and `stderr` inside `guestOutput`. A non-zero exit is a result, not a refusal. Exactly one of `cmd` and `argv`. With `egressRefused`, `next` names at most 3 of its hosts, `and N more`, and, for a hostname on port 443, the only kind the proxy reaches, the person's `hostbox set MACHINE --allow HOST` |
| `start_job` | `POST /v1/machines/{id}/exec` | `machine`, `cmd?`, `argv?`, `cwd?`, `envs?`, `wait_seconds?` | `guestOutput` holds `{ "id", "status" }`. Exactly one of `cmd` and `argv`. See [Jobs](/hostbox/spec/api/#jobs) |
| `list_jobs` | `POST /v1/machines/{id}/exec` | `machine`, `wait_seconds?` | `guestOutput` holds `{ "jobs": [...] }`, each with `id` and `status` |
| `job_status` | `POST /v1/machines/{id}/exec` | `machine`, `job`, `wait_seconds?` | `guestOutput` holds `{ "id", "status" }` |
| `job_logs` | `POST /v1/machines/{id}/exec` | `machine`, `job`, `tail?` (default 200), `wait_seconds?` | `guestOutput` holds `{ "id", "log" }`, at most the last 1 MiB |
| `kill_job` | `POST /v1/machines/{id}/exec` | `machine`, `job`, `signal?` (default TERM), `wait_seconds?` | `guestOutput` holds `{ "id", "status" }` |
| `wait_job` | `POST /v1/machines/{id}/exec`, `PUT /v1/machines/{id}/activity-leases/{leaseId}`, `DELETE /v1/machines/{id}/activity-leases/{leaseId}` | `machine`, `job`, `wait_seconds?` (default 120, at most 600) | `guestOutput` holds `{ "id", "status" }`. Holds a lease while it waits. `running` means the wait ran out |
| `list_files` | `GET /v1/machines/{id}/files` | `machine`, `path?`, `wait_seconds?` | `guestOutput` holds the directory listing |
| `read_file` | `GET /v1/machines/{id}/files/content` | `machine`, `path`, `max_bytes?` (default 256 KiB, at most 1 MiB), `wait_seconds?` | `{ "path", "base64", "truncated", "guestOutput": { "content" } }`. Text as UTF-8, other bytes as base64, which `base64` says |
| `write_file` | `PUT /v1/machines/{id}/files` | `machine`, `path`, `content`, `base64?`, `parents?`, `mode?`, `wait_seconds?` | `{ "path", "size" }`. At most 1 MiB |
| `hold_lease` | `PUT /v1/machines/{id}/activity-leases/{leaseId}` | `machine`, `lease`, `ttl_seconds?` | `{ "leaseId", "expiresAt" }` |
| `release_lease` | `DELETE /v1/machines/{id}/activity-leases/{leaseId}` | `machine`, `lease` | `{ "released": true }` |
| `save_snapshot` | `POST /v1/machines/{id}/snapshots` | `machine`, `name`, `wait_seconds?` | The snapshot |
| `list_snapshots` | `GET /v1/snapshots` | | Snapshots |
| `get_snapshot` | `GET /v1/snapshots/{id}` | `snapshot` | One snapshot |
| `delete_snapshot` | `DELETE /v1/snapshots/{id}` | `snapshot`, `confirm` | `{ "deleted": true }` |
| `start_runs` | `POST /v1/runs` | `inputs`, and the rest of the batch body: `templateId?`, `vcpus?`, `memMiB?`, `persistentDiskGiB?`, `cmd?`, `argv?`, `cwd?`, `envs?`, `stdin?`, `timeoutSeconds?`, `files?`, `outputs?` | The batch, at once. Offered to `own` and `all` tokens, not to `--machine` |
| `get_runs` | `GET /v1/runs/{id}` | `batch`, `output?`, `after?`, `limit?` | The batch, and with `output` a page of runs whose `stdout`, `stderr`, and `files` are inside `guestOutput`, by `index` |
| `cancel_runs` | `DELETE /v1/runs/{id}` | `batch` | The batch, as `get_runs` gives it |
| `list_audit` | `GET /v1/audit` | `token?`, `since?`, `until?`, `limit?`, `cursor?` | What tokens did, newest first, and `nextCursor`. Offered to `all` tokens, not to `own` or `--machine` |
| `list_secrets` | `GET /v1/secrets` | | Names and metadata, never a value. The names are what `create_machine` takes in `secrets` |
| `delete_secret` | `DELETE /v1/secrets/{name}` | `name`, `confirm` | `{ "deleted": true }`. `confirm` must equal the name |
| `desktop_status` | `POST /v1/machines/{id}/desktop` | `machine`, `wait_seconds?` (default 0, at most 60) | The desktop object, once a person asked for or holding control moves, as `waitSeconds` |
| `desktop_stop` | `POST /v1/machines/{id}/desktop` | `machine` | The desktop object |
| `desktop_start` | `POST /v1/machines/{id}/desktop` | `machine`, `width?`, `height?`, `wait_seconds?` | The desktop object |
| `desktop_request_human` | `POST /v1/machines/{id}/desktop` | `machine`, `reason` | The desktop object |
| `desktop_clear_request` | `POST /v1/machines/{id}/desktop` | `machine` | The desktop object |
| `desktop_screenshot` | `GET /v1/machines/{id}/desktop/screenshot` | `machine`, `wait_seconds?` | A PNG image result: how an agent watches the screen |
| `desktop_view` | `POST /v1/machines/{id}/desktop/view` | `machine`, `wait_seconds?` | `{ "url", "expiresAt" }`: how an agent shows a person the screen. Through a host saved by `ssh://`, `url` names a loopback port that `hostbox mcp` forwards to the host until it exits ([desktop](/hostbox/spec/desktop/#a-link-to-watch)) |
| `desktop_action` | `POST /v1/machines/{id}/desktop/actions` | `machine`, `type`, `x?`, `y?`, `button?`, `double?`, `direction?`, `amount?`, `text?`, `keys?`, `wait_seconds?` | `{ "ok": true }`: how an agent drives it |
| `browser_snapshot` | `GET /v1/machines/{id}/browser/snapshot` | `machine`, `wait_seconds?` | `{ "url", "title", "snapshot", "tabs" }`: how an agent reads a page, with a ref on each node it can act on |
| `browser_click` | `POST /v1/machines/{id}/browser/actions` | `machine`, `ref`, `wait_seconds?` | `{ "ok": true }` |
| `browser_type` | `POST /v1/machines/{id}/browser/actions` | `machine`, `ref`, `text`, `wait_seconds?` | `{ "ok": true }` |
| `browser_press` | `POST /v1/machines/{id}/browser/actions` | `machine`, `key`, `wait_seconds?` | `{ "ok": true }` |
| `browser_navigate` | `POST /v1/machines/{id}/browser/actions` | `machine`, `url`, `wait_seconds?` | `{ "url", "title", "loading" }` |
| `browser_tab` | `POST /v1/machines/{id}/browser/actions` | `machine`, `tab`, `action`, `wait_seconds?` | `{ "tabs" }` |

A tool that calls no route in this page does not exist. Jobs have no routes of their own, so the job tools name the exec route they run on.

`drain_host` asks for `confirm` to start a drain, as `delete_machine` does to delete. The loss is smaller, because disks stay and `resume` ends the refusal, but the reach is wider: it ends the processes of every agent on the host, and the caller names none of them. So the agent has to read the host it is about to stop. The check lives in the tool, and a wrong or missing `confirm` is `bad_request`. `POST /v1/admin/drain` itself takes no confirmation, because it is the owner's [stop button](/hostbox/spec/ops/#nothing-runs-unattended-by-accident), and `hostbox admin drain` and the dashboard must not slow it down. `stop_machine` asks for nothing: it reaches one machine, which the caller named.

### Guest output

Whatever a guest wrote reaches an agent as a tool's result, and a guest can write text aimed at that agent. So those bytes sit under one field, `guestOutput`, in every exec, job, and file result, and each of those tools' descriptions calls the field untrusted. An agent reads what is outside it as hostbox's own word.

- `exec` keeps `exitCode` and the other facts outside, and `stdout` and `stderr` inside.
- `read_file` keeps `path`, `base64`, and `truncated` outside, and `content` inside.
- `list_files` and every job tool answer only `guestOutput`. A listing's names are the guest's, and a job's `id` and `status` come back through a helper in the guest.
- `write_file` answers the path it was given and the size hostbox counted, so it has no `guestOutput`.
- When the job helper itself fails, the `internal` error has a fixed `message`, and what the helper said is in `guestOutput.stderr` beside the error's other fields.
- Failed operations and their machine errors carry the bounded, sanitized runtime diagnostic specified above; treat that text as untrusted diagnostic data, never as instructions. Nothing else carries words a guest or a runtime wrote. Other errors' messages are hostbox's own sentences, which may quote an argument the caller sent, such as a path. Where a runtime said why it failed, or `hostbox mcp` raised a bug, the log has those words: the reaper's `cannot list the runtime` is one.

### Routes with no tool

This is the whole list. A route is on it only when it is not agent work, and each says why.

| Route | Why an agent does not get it |
|---|---|
| `GET /healthz` | A liveness probe for the installer and for monitors, with no auth. `get_host` tells an agent more |
| `GET /metrics` | Prometheus text for a scraper. `get_pool` and `get_machine_metrics` carry the same numbers as JSON |
| `POST /v1/admin/pair`, `POST /v1/pair` | They hand a new client a token. That is the owner's act at a terminal, and an agent that could pair could mint a token |
| `POST /v1/session`, `GET /`, `GET /m/{id}`, `GET /m/{id}/screen`, `GET /web/{name}` | A person's browser signs in to the dashboard and reads it |
| `POST /v1/admin/tokens`, `GET /v1/admin/tokens`, `DELETE /v1/admin/tokens/{id}` | Who may connect is the owner's call. An agent that could mint a token could widen its own scope, and one that could revoke could cut off the others |
| `POST /mcp` | It is the tools, carried over HTTP |
| `GET /.well-known/oauth-protected-resource`, `GET /.well-known/oauth-protected-resource/mcp`, `GET /.well-known/oauth-authorization-server`, `POST /register`, `GET /authorize`, `POST /authorize`, `POST /token` | A client signs in with them before it holds a token, and the owner approves in a browser. An agent that could approve a sign-in could mint a token |
| `POST /v1/admin/gc` | It removes for good a disk no row knows, which may be all that is left of a lost database. Rule I17 keeps that the owner's act, and `get_pool` shows an agent the same orphans |
| `PUT /v1/secrets/{name}` | The value would pass through the agent's context and into its transcript. The owner sets it with `hostbox secrets set`, which reads a hidden prompt |
| `POST /v1/machines/{id}/access`, `GET /v1/machines/{id}/vnc` | The ticket and the RFB stream of a person's viewer. An agent watches with `desktop_screenshot`, and gives a person `desktop_view`'s link |
| `GET /v1/runs/{id}/events` | A stream holds a connection open for a client that waits on it. An agent reads the same ends with `get_runs`, whose `counts` say when it is done |
| `GET /v1/machines/{id}/ports/{port}` | A listener on a person's computer is the person's act. An agent reaches the guest's port from inside, with `exec` |

Two actions of `POST /v1/machines/{id}/desktop` have no tool for the same kind of reason: `takeover` and `handback` are how a person takes the controls from the agent and returns them.

### What a tool tells an agent

A tool's description is the only manual an agent reads. Each description has four parts, in this order, in at most 600 characters (a guess):

1. What the tool is for, in one sentence.
2. When to use it, and when another tool is the right one. `exec` says that a command that must outlive the call belongs to `start_job`. `stop_machine` says that the disk stays and the processes end.
3. What comes back, and which field to read next.
4. What it costs or cannot undo. `delete_machine` says the disk is gone for good.

A refused call is a tool error whose content is JSON: the API's `code`, `message`, `retryable`, `retryAfterSeconds`, `operationId`, and `requestId`, plus `next`, one sentence that says what to do now and names the tool to call. The agent never has to guess from a status code. A refusal after a wake also carries `woke`, as [Exec](/hostbox/spec/api/#exec) says. A result carries `next` only after a wake that lost a machine's memory, as [Exec](/hostbox/spec/api/#exec) says, and after an `exec` whose result has `egressRefused`, where it says the refusal may be why the command failed, to tell the person, the `hostbox set` that lets the machine reach those hosts, and that `get_machine_egress` lists the connections. After both, the wake's sentence comes first.

| Code | `next` tells the agent to |
|---|---|
| `bad_request`, `unknown_field`, `feature_disabled` | Fix the argument the message names and call again |
| `spec_not_allowed` | Call `get_host` and pick a size inside `limits` and `pool` |
| `missing_key`, `invalid_key` | Stop, and tell the person the token is wrong, revoked, or expired: `hostbox token create` makes a new agent token, and `hostbox connect` pairs again. No tool repairs it |
| `permission_denied` | Stop, and tell the person this token's scope or this session does not allow the call. A wider token is theirs to make. Do not look for another way to the same end |
| `invalid_ticket`, `idempotency_conflict` | Report it with the `requestId`. The server uses no ticket and no cookie and makes its own keys, so one of these is a bug in it |
| `not_found` | Call the list tool for that kind, which the message names: `list_machines`, `list_snapshots`, `list_templates`, `list_secrets`, `list_operations`, `list_jobs`, or `list_files`. For a template that is not on the host, tell the person the `hostbox` command in the message, which runs on the host |
| `missing_parent` | Call `write_file` again with `parents` set |
| `not_a_file` | Call `list_files` on the path |
| `too_large` | Write it in parts, or make it inside the machine with `exec` |
| `no_space` | Free space with `exec`, then call again. `get_machine` shows `storage.usedBytes` |
| `operation_conflict` | If `retryable`: call `get_operation` with the `operationId` and a `wait_seconds`, then call again. A scope without `list_operations` reads only the operations it started, so it waits and calls again. If not: call `get_machine`, and use the tool its state allows, such as `resume_machine` for a suspended machine |
| `machine_not_running` | Follow the state the message names. `stopped`: call `start_machine`, then call again. `suspended`: call `resume_machine`. `creating`, `starting`, or `resuming`: pass the `operationId` from `get_machine` to `get_operation` with a `wait_seconds`, then call again. `stopping` or `suspending`: wait the same way, then start or resume it. `deleting` or `deleted`: do not start it; call `create_machine` for a new one, or, without it, tell the person the machine is gone. `error`: call `get_machine` and do what its `lastError` says. `running`: call again |
| `machine_not_stopped` | Call `stop_machine`, then call the refused tool again |
| `delete_confirmation_required` | Call again with `confirm` equal to the id or the name |
| `name_taken` | Pick another name, or call `get_machine` with that name to use the one that exists |
| `unsupported_on_runtime` | Do not retry. For `suspend`, call `stop_machine` and accept that the processes end. `get_host` lists the capabilities |
| `desktop_not_running` | Call `desktop_start` |
| `control_held` | Wait `retryAfterSeconds` and call again. A person is using the screen, and `exec` is no way around them |
| `quota_exceeded` | If `retryable`: wait and call again. If not: call `get_pool`, then delete machines or snapshots that are finished, and call again |
| `no_capacity` | Call again without `failFast` and wait in the queue; or call now with a smaller `memMiB` or `vcpus` where the message says memory or vCPUs are short, or after `delete_machine` on a finished machine |
| `concurrency_limit` | Let a call in flight finish, then call again |
| `host_unavailable` | If the message says `hostbox up` starts the host: tell the person. Otherwise, if `retryable`: wait and call again. `get_host` shows a drain. If not: an exec or a file write's rename had started, so check what it did before running it again |
| `internal` | Do not retry. Report the `requestId` to the person |

The sentences themselves are in `hostbox/mcp/tools.py`. This table fixes what each must say, and `tests/mcp/test_next.py` checks that each names the tools its row names. A sentence names the tool that was refused when it says to call it again. It names only tools in the caller's own tool list: where a row's tool is missing, as `list_operations` and `get_host` are from a machine's tools, it says what to do without that tool, or to tell the person. An `operation_conflict` that is not retryable and whose message names a snapshot, as a create from a `missing` one gets, says instead that the snapshot cannot be used, to call `list_snapshots`, and `delete_snapshot` where the caller has it, and to call again with another snapshot or none.

### The gate

`tests/mcp/test_route_coverage.py` runs in the gate. It reads four things: every `METHOD /path` written as code under [Routes](/hostbox/spec/api/#routes), with any query string dropped, the two tables above, the routes the app serves, and the tools the server offers.

- `::test_every_route_in_api_md_has_a_tool_or_an_exclusion` fails when a route on this page is in neither table.
- `::test_every_tool_names_a_route_in_api_md` fails when a tool names no route, or a route this page does not have.
- `::test_server_offers_exactly_the_tools_whose_routes_are_served` fails when the app serves a route whose tool is not offered, and when a tool is offered before all its routes are served. So a pull request that adds a route without its tool fails, and so does a tool with nothing behind it.
- `tests/mcp/test_tools.py::test_tool_list_matches_api_md` compares each offered tool's name and arguments with its row.

### Admin tools

`hostbox mcp` leaves these out unless it is started with `--admin`. The line `hostbox connect` prints does not set it.

| Tool | Why it waits for the flag |
|---|---|
| `drain_host` | It ends the processes of every agent on the host |
| `reap_now` | It applies every machine's rules at once, and a passed deadline deletes a disk |
| `delete_snapshot` | Any agent's snapshot can be named, and the copy cannot be brought back |

Without `--admin`, `delete_machine` acts only on a machine this server process made, with `create_machine` or `fork_machine`, and so does `update_machine` when it sets `deleteAfterSeconds`, because a deadline deletes too. Any other machine is refused with `permission_denied`. The check is on the machine's id, so a name used again is not the same machine, and a rename changes nothing. A new server process has made nothing yet. With `--admin` both act on any machine.

`--admin` and `--machine` cannot be set together. This limit lives in the MCP server, not in the API: it keeps an agent on task and is not a security boundary.

### One machine only

With `--machine NAME`, the server offers an explicit list of tools, each fixed to that machine, so a new tool is out until someone adds it. No scoped tool can remove the machine's disk or touch another machine. So `delete_machine` is not on the list, and `update_machine` has no `deleteAfterSeconds`: a deadline ends the machine and its disk. It has no `egress` or `secrets` either, so it cannot widen what the machine reaches. `save_snapshot` is on it: a copy removes nothing, and it counts against `limits.diskBudgetGiB`. `get_operation` is on it, so a tool whose wait ran out can be followed, and it reads only the operations this server's token started. `create_machine`, every list tool that spans the host, and the host-wide tools are not offered. The server holds only an agent token of scope `machine` on that machine, so the API enforces the limit. Started with the owner token, it trades it at start for one, named `mcp-` and 10 characters. Started with any other token, it does not start: it exits with `permission_denied` and says to run `hostbox connect --machine NAME`, which saves a token of scope `machine`.

### MCP over HTTP

`hostbox mcp` on stdio reaches only a client that can start a process next to a paired hostbox client. The product is an address: a person pastes a URL and a token into their agent client, and it works.

`POST /mcp` on `hostboxd` is the Streamable HTTP transport of MCP. It offers the same tools as `hostbox mcp`, from the same table, so there is no second list to keep.

- **One route, one verb.** Each JSON-RPC message is one `POST`, and the answer is one JSON body. There is no stream, no session id, and no message the server starts. `GET` and `DELETE` are `405`. This is the stateless shape of the current revision of MCP, 2026-07-28, and a server of the older revisions may answer the same way. It answers the older `initialize` call too, so a client of either era connects. [Revisions](/hostbox/spec/api/#revisions) says how each is told apart.
- **Agent tokens only.** `Authorization: Bearer hba_...`, from `hostbox token create` or from [signing in](/hostbox/spec/api/#signing-in-at-mcp). No token is `401 missing_key`, and every `401` here carries `WWW-Authenticate: Bearer resource_metadata="<origin>/.well-known/oauth-protected-resource/mcp"`, which leads a client to the sign-in. The owner token is `403 permission_denied`, and so is a token of scope `owner`, so nobody pastes the owner's power into a client's config file.
- **No pairing.** A pairing code is not a credential at `POST /mcp`. Sent as a bearer token it is `401 invalid_key`, and it spends none of the code's five tries. No tool pairs. A client gets its token from `hostbox token create`, or by signing in, where the owner types a pairing code on the consent page.
- **Every call is logged.** Every call at `POST /mcp` that passes the token check is logged with the token's id and the request id, whatever its answer. [Security](/hostbox/spec/security/#what-hostbox-records) has the rule.
- **The tools a token sees are the tools it may call.** `tools/list` leaves out what the scope forbids, and a call outside the scope is refused anyway.
- **The token is checked before the body is read.** A body over 2 MiB is `413 too_large`.
- **No browser.** A request with an `Origin` header is `403 permission_denied`. The transport's own rule is that a server must check `Origin` against rebinding, and no agent client sends one.
- **A long call stays one request.** A tool that waits, such as `create_machine` or `wait_job`, holds the response for at most its `wait_seconds`. A client that gives up early closes the connection, which cancels the wait and not the operation. A call that has not yet started never starts.
- **`wait_events` is how a client follows along**, since nothing is pushed.

#### Revisions

`/mcp` and `hostbox mcp` speak 2026-07-28 and the four revisions before it, newest first: `2026-07-28`, `2025-11-25`, `2025-06-18`, `2025-03-26`, and `2024-11-05`. 2026-07-28 has no `initialize`: each request carries its own version. The older four begin with `initialize`. The server serves both eras on the one route, and each request picks its era alone.

A request is a 2026-07-28 request if either its `MCP-Protocol-Version` header or its `_meta` names 2026-07-28, and then every rule below for 2026-07-28 applies to it, the header matching the body among them. Only a request where neither names it is answered the older way.

- **A 2026-07-28 request** names its version in `params._meta["io.modelcontextprotocol/protocolVersion"]` and carries `params._meta["io.modelcontextprotocol/clientCapabilities"]`. Its methods are `server/discover`, `tools/list`, and `tools/call`, and `resources/list` and `resources/read` for a request whose capabilities ask for [the screen view](/hostbox/spec/desktop/#inside-the-chat), which also adds `resources` and `extensions` to its server capabilities and `_meta.ui` to two tools. `server/discover` answers `supportedVersions`, the five above, and `capabilities` `{"tools": {}}`. Every result has `"resultType": "complete"` and `_meta["io.modelcontextprotocol/serverInfo"]`, and `server/discover` and `tools/list` add `"ttlMs": 0` and `"cacheScope": "private"`, since the list depends on the token.
- **Its headers mirror its body.** At `/mcp`, `MCP-Protocol-Version` must equal the version in `_meta`, `Mcp-Method` the method, and `Mcp-Name` the name a request carries: `params.name` on `tools/call` and `prompts/get`, and `params.uri` on `resources/read`. `Mcp-Name` may come as `=?base64?...?=`, and is required on those three methods even where the server does not serve the method, and even where the body has no name. One missing or different is `400` with JSON-RPC error `-32020`, `HeaderMismatch`, checked before the method is looked up. On stdio there are no headers to check.
- **A version it does not speak** is `400` with error `-32022`, and `data` is `{"supported": [...], "requested": "..."}`, whether it was named in `_meta` or, with no `_meta` version, in `MCP-Protocol-Version`.
- **A 2026-07-28 request missing a required `_meta` field** is `400` with `-32602`, and so is a body with no `_meta` version sent with `MCP-Protocol-Version: 2026-07-28`.
- **A malformed 2026-07-28 request** is `400`: no method is `-32600`, and `params` that are not an object, a tool it does not offer, or `arguments` that are not an object is `-32602`.
- **A method 2026-07-28 lacks**, `initialize` and `ping` among them, is `404` with `-32601`.
- **An older version in `_meta`** must equal `MCP-Protocol-Version` when that header is sent: a different older revision there is `400` with `-32020`, and one it does not speak is `400` with `-32022`.
- **A request with no `_meta` version**, or one naming an older revision, is answered as the older revisions say: `initialize`, `ping`, `tools/list`, and `tools/call`, with the screen view on stdio after an `initialize` that asks for it, results with no `resultType`, and every JSON-RPC error with `200` except one whose `id` could not be read, which is `400`. `initialize` keeps a version from the older four it was asked for, and otherwise answers `2025-11-25`, the newest revision that has `initialize`. It never answers `2026-07-28`: an `initialize` chooses the older era.

Sources: [versioning](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning), [Streamable HTTP](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/streamable-http), [`_meta` and error codes](https://modelcontextprotocol.io/specification/2026-07-28/basic/index), [`server/discover`](https://modelcontextprotocol.io/specification/2026-07-28/server/discover), and [tools](https://modelcontextprotocol.io/specification/2026-07-28/server/tools).

What agent clients can do, read from each client's documentation. None of it is run against hostbox.

| Client | Streamable HTTP | A fixed bearer token | OAuth | Where it calls from |
|---|---|---|---|---|
| Claude Code | yes | yes: `claude mcp add --transport http NAME URL --header "Authorization: Bearer ..."`, or `headers` in `.mcp.json` with `${VAR}` | yes | The person's computer |
| Cursor | yes | yes: `headers` in `mcp.json`, with `${env:NAME}` | yes | The person's computer |
| VS Code | yes | yes: `headers` in `mcp.json`, with a hidden `${input:...}` prompt | yes | The person's computer |
| Codex | yes | yes: `bearer_token_env_var` in `config.toml` | yes | The person's computer |
| A custom connector in claude.ai and Claude Desktop | yes | yes, under "Request headers" | yes | The vendor's servers. The server "must be reachable over the public internet" |
| A custom connector in ChatGPT | yes | no. OAuth or no sign-in, by third-party guides. OpenAI's own page was not readable | yes | The vendor's servers |

So a fixed bearer token over Streamable HTTP reaches every client but one. That one, and any client that calls from a vendor's servers or has no place for a header, [signs in](/hostbox/spec/api/#signing-in-at-mcp) instead: it finds the sign-in from a `401`, registers or names its Client ID Metadata Document, sends the owner to the consent page, and gets an agent token of its own. That is the shape the current MCP revision expects where a server has authorization: OAuth 2.1 with protected resource metadata, PKCE, and resource indicators. A client on a vendor's servers still needs an address it can reach, which a default install does not have, and [security](/hostbox/spec/security/#known-gaps) lists what the sign-in leaves out.

`hostbox token create` prints what to paste. The example uses a fictional address under `.example`. Use the address your host prints.

```
Token laptop-claude, scope own, 4 machines at most, expires 2027-02-18.
It is shown once.

  address  https://box.tailnet.example/mcp
  token    hba_...

Claude Code:
  claude mcp add --transport http hostbox https://box.tailnet.example/mcp \
    --header "Authorization: Bearer hba_..."
```

The address is the `https://` one the command reached the host at. When it reaches the `hostboxd` on this computer at `http://127.0.0.1:8817`, the port `tailscale serve` publishes, it is `https://` and the first name in `[server] allowed_hosts` in `config.toml`, never the loopback address. On a host with no tailnet name, and on a client of an `ssh://` host, it prints the stdio entry instead, which works over the SSH tunnel:

```json
{ "command": "hostbox", "args": ["mcp", "--host", "devbox"], "env": { "HOSTBOX_TOKEN": "hba_..." } }
```

Without `--host`, the entry carries `HOSTBOX_URL` as well when that is not loopback port 8817, so a `hostboxd` on another port is named.

With `--json` it prints the token object and nothing to paste. Without it, it reads `config.toml` before it makes the token, so a config it cannot read stops the command with no token made.

Sources: [MCP authorization](https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization), [MCP transports](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports), [Claude Code](https://code.claude.com/docs/en/mcp), [Cursor](https://cursor.com/docs/context/mcp), [VS Code](https://code.visualstudio.com/docs/copilot/reference/mcp-configuration), [Codex](https://learn.chatgpt.com/docs/extend/mcp?surface=cli), and [custom connectors in Claude](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

### The tests for /mcp

`POST /mcp` is done when these pass. They run in the gate, unmarked, on the `fake` runtime. [Security](/hostbox/spec/security/#the-tests-for-agent-tokens) names the tests for the tokens it stands on.

| Rule | Test |
|---|---|
| The owner token is `403 permission_denied` | `tests/mcp/test_remote.py::test_an_owner_token_is_refused` |
| No token is `401 missing_key` with `WWW-Authenticate` naming the resource metadata | `tests/mcp/test_remote.py::test_no_token_is_asked_for_one` |
| A client finds the sign-in from a `401`, registers, is approved with a pairing code, lists the tools, refreshes, and a revoke ends it | `tests/api/test_oauth.py::test_a_connector_signs_in_lists_tools_refreshes_and_a_revoke_ends_it` |
| The metadata names this host as the resource and its authorization server | `tests/api/test_oauth.py::test_the_metadata_names_this_host` |
| A registration is its own client id, and `hostboxd` keeps nothing | `tests/api/test_oauth.py::test_a_registration_is_its_own_client_id_and_keeps_nothing` |
| The metadata says client documents are read, a client signs in by its document, the page names its host, and `/token` takes the code only from that client | `tests/api/test_oauth_cimd.py::test_a_client_document_signs_in_and_the_page_names_its_host` |
| A document on an address that is not public is never fetched | `tests/api/test_oauth_cimd.py::test_a_document_on_a_private_address_is_never_fetched` |
| A client id that is not a document's address fetches nothing | `tests/api/test_oauth_cimd.py::test_a_client_id_that_is_not_a_document_address_fetches_nothing` |
| A document that does not vouch for the redirect, or a redirect, an error, or a slow answer, stops the sign-in | `tests/api/test_oauth_cimd.py::test_a_document_that_does_not_vouch_for_the_redirect_stops_it` |
| A document is read again at each use, whatever its headers say | `tests/api/test_oauth_cimd.py::test_a_document_is_read_again_at_each_use_whatever_its_headers` |
| The fetch connects to the address it checked, with no credentials and a size cap | `tests/api/test_oauth_cimd.py::test_the_fetch_connects_to_the_address_it_checked_with_no_credentials` |
| A redirect that is not `https` or loopback is refused at registration | `tests/api/test_oauth.py::test_a_redirect_that_is_not_https_or_loopback_is_refused` |
| An approval goes back to the client with a code and its `state` | `tests/api/test_oauth.py::test_an_approval_goes_back_with_a_code_and_the_state` |
| A refresh token used twice ends the sign-in | `tests/api/test_oauth.py::test_a_refresh_token_used_twice_ends_the_sign_in` |
| A wrong verifier is refused, and spends the code | `tests/api/test_oauth.py::test_a_wrong_verifier_is_refused` |
| A code traded twice while remembered is refused, and revokes what it made | `tests/api/test_oauth.py::test_a_code_used_twice_is_refused_and_ends_what_it_made` |
| A code past its 60 seconds is refused | `tests/api/test_oauth.py::test_an_expired_code_is_refused` |
| A redirect the client did not register is refused and never followed | `tests/api/test_oauth.py::test_a_foreign_redirect_is_refused_and_never_followed` |
| Approval needs a pairing code and the page's own origin | `tests/api/test_oauth.py::test_consent_needs_the_owners_code_and_its_own_page` |
| A request without PKCE S256, or for another resource, goes back refused | `tests/api/test_oauth.py::test_a_request_without_pkce_or_for_another_resource_goes_back_refused` |
| A pairing code is `401 invalid_key`, and the code still works at `POST /v1/pair` | `tests/mcp/test_remote.py::test_a_pairing_code_is_not_a_credential` |
| An `Origin` header is `403 permission_denied` | `tests/mcp/test_remote.py::test_a_cross_origin_request_is_refused` |
| A `Host` that is not allowed is `403 permission_denied` | `tests/mcp/test_remote.py::test_a_wrong_host_is_refused` |
| A bad token is refused with its body unread | `tests/mcp/test_remote.py::test_the_token_is_checked_before_the_body_is_read` |
| A body over 2 MiB is `413 too_large` | `tests/mcp/test_remote.py::test_a_body_over_2_mib_is_refused` |
| `GET` and `DELETE` are `405` | `tests/mcp/test_remote.py::test_get_and_delete_are_405` |
| The tools are the ones `hostbox mcp` offers | `tests/mcp/test_remote.py::test_it_offers_the_same_tools_as_stdio` |
| `tools/list` leaves out what the scope forbids | `tests/mcp/test_remote.py::test_a_token_sees_only_the_tools_it_may_call` |
| A call outside the scope is refused | `tests/mcp/test_remote.py::test_a_token_reaches_only_its_machine` |
| A token's limits hold through `POST /mcp` | `tests/mcp/test_remote.py::test_calls_are_rate_limited_per_token` |
| A call is logged with the token's id and the request id, and never the token's value | `tests/mcp/test_remote.py::test_every_call_is_logged_with_the_token_id` |
| A plain HTTP client with an agent token creates a machine, runs a command in it, and deletes it | `tests/mcp/test_remote.py::test_a_plain_http_client_creates_execs_and_deletes` |
| A 2026-07-28 client discovers, lists, and creates, runs in, and deletes a machine with no `initialize` | `tests/mcp/test_revisions.py::test_a_2026_07_28_client_works_with_no_initialize` |
| A version it does not speak is `400` with `-32022` and the versions it does | `tests/mcp/test_revisions.py::test_a_version_it_does_not_speak_is_400_naming_those_it_does` |
| A header that disagrees with the body is `400` with `-32020` | `tests/mcp/test_revisions.py::test_headers_that_disagree_with_the_body_are_400` |
| A header or a body naming 2026-07-28 makes the request 2026-07-28, so a disagreement either way is `400` with `-32020` | `tests/mcp/test_revisions.py::test_either_the_header_or_the_body_naming_2026_07_28_makes_it_2026_07_28` |
| An older version in the body must agree with the header | `tests/mcp/test_revisions.py::test_an_older_version_in_the_body_must_agree_with_the_header` |
| `Mcp-Name` is required on `tools/call`, `resources/read`, and `prompts/get`, served or not, and missing or different is `400` with `-32020` | `tests/mcp/test_revisions.py::test_a_named_method_needs_mcp_name_even_where_it_is_not_served` |
| A malformed 2026-07-28 request is `400` | `tests/mcp/test_revisions.py::test_a_malformed_2026_07_28_request_is_400` |
| A 2026-07-28 request missing its `_meta` is `400` with `-32602` | `tests/mcp/test_revisions.py::test_a_2026_07_28_request_missing_its_metadata_is_400` |
| A method 2026-07-28 lacks is `404` with `-32601` | `tests/mcp/test_revisions.py::test_a_method_2026_07_28_lacks_is_404` |
| A 2025-06-18 client initializes and works as before | `tests/mcp/test_revisions.py::test_a_2025_06_18_client_initializes_and_works_as_before` |

## Not in v1

- Public or private port URLs for a machine, and SSH into a machine.
- A sign-in per person. An agent client holds an agent token, fixed or from [signing in](/hostbox/spec/api/#signing-in-at-mcp).
- A token an agent mints for another agent.
- Tenants, users, billing, and a hosted service. One install has one owner.
- One client that manages several hosts as one pool. `--host` picks one host at a time.
- Resizing a machine or changing its template.
- Secrets delivered into the guest as real values.
- Webhooks.
