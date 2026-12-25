# Python and TypeScript clients

Give a program a machine, run `echo hello`, then delete the machine and its disk. Both examples use the real HTTP API with the `fake` runtime. It simulates a few commands, so you can try the clients without Docker or a Linux host.

## Start a private lab

[Check out the source](/hostbox/setup/#check-the-source) on macOS or Linux and open a fresh Bash at the repository root. You’ll need `jq` to read the token. Follow [Prepare a local lab](/hostbox/quickstart/#prepare-a-local-lab) through `source docs/guide/lab.bash`. That installs the Python client alongside the CLI. For TypeScript you also need Node 20 or newer.

Stay in that shell. Start a fresh daemon and make a token with scope `own`. It can see only machines it creates. Keep shell tracing off so the token stays out of logs.

```bash
set +x
unset sdk_token
lab-start && lab-owned &&
sdk_token=$(hostbox-lab token create sdk-demo --json |
  jq -er 'select(.scope == "own") | .token | select(startswith("hba_"))') &&
echo 'Client ready'
```

Continue only if you see `Client ready`. Choose one example below. Each passes the lab address and token just to the example process. Unlike the [CLI](/hostbox/reference/configuration/#client), the SDKs ignore saved hosts and the keychain. Without an explicit address they default to `http://127.0.0.1:8817`. The lab picks its own port.

## Python

Run this at the checkout root. The SDK supports Python 3.11 and newer. The lab uses Python 3.13.

```bash
lab-owned && HOSTBOX_URL="${LAB:?}" HOSTBOX_TOKEN="${sdk_token:?}" .venv/bin/python - <<'PY'
import os
from hostbox_sdk import Hostbox

if not all(os.environ.get(k, "").strip() for k in ("HOSTBOX_URL", "HOSTBOX_TOKEN")):
    raise SystemExit("Set the lab URL and token first")

with Hostbox() as hostbox:
    machine = hostbox.create(name="demo")
    try:
        result = machine.exec("echo hello")
        print(result.exit_code, result.stdout, end="")
    finally:
        machine.delete()
PY
```

## TypeScript

The TypeScript package includes an ES module and type declarations. Run the module with Node from its own directory so the import resolves to this checkout. You don't need a registry install.

```bash
lab-owned && (cd sdk/typescript &&
  HOSTBOX_URL="${LAB:?}" HOSTBOX_TOKEN="${sdk_token:?}" node --input-type=module) <<'JS'
import { Hostbox } from "hostbox-sdk"

if (!process.env.HOSTBOX_URL?.trim() || !process.env.HOSTBOX_TOKEN?.trim()) {
  throw new Error("Set the lab URL and token first")
}

const hostbox = new Hostbox()
const machine = await hostbox.create({ name: "demo" })
try {
  const result = await machine.exec("echo hello")
  console.log(result.exitCode, result.stdout)
} finally {
  await machine.delete()
}
JS
```

## Check the result and finish

Expect `0 hello`. The zero is the guest command's exit code. A nonzero exit also returns a result, so check the code before using the output. If `truncated` is true, stdout or stderr exceeded 1 MiB. Use `exec_stream` in Python or `execStream` in TypeScript for the full stream.

Both examples delete by the returned machine ID in `finally`. Check that the lab has no machines left, then stop it and discard its private files, including the token database.

```bash
lab-owned && hostbox-lab ls --json | jq -e '.machines == []' &&
unset sdk_token && lab-finish
```

Expect `true`. Exit this Bash after shutdown. If an example failed, inspect `hostbox-lab ls --json` and the operation below first. When you're done inspecting this disposable lab, run `unset sdk_token` and `lab-finish`. If shutdown fails, keep `$LAB_DIR` and check its log. Never substitute plain `hostbox` for a lab command.

## When a reply is late or lost

A create has two IDs. The server accepts the request with HTTP `202` and an [operation](/hostbox/spec/api/#operation) ID (`op_…`). The SDK waits for success and returns a machine (`m_…`). A timeout can happen before the example reaches `finally`.

- **Still waiting?** Python's `timeout=` and TypeScript's `{ timeout }` set a polling budget in seconds after submission. Expiry stops the wait. The host keeps working. The `TimeoutError` message names the operation.
- **Have the operation ID?** With the same token and host, use [`GET /v1/operations/{id}?wait=25s`](/hostbox/spec/api/#service). Repeat for `queued` or `running`. Even HTTP `200` can carry `failed`, so check `state` and `error.code`. On `succeeded`, verify `machineId` and the machine's current state before continuing or deleting it.
- **Lost the first reply?** The SDK reuses its `Idempotency-Key` for automatic retries. Calling `create` again generates a new key by default. If your program needs to recover across calls, save a fresh key before submission. Use `hostbox.create(name="demo", idempotency_key=key)` or `await hostbox.create({ name: "demo" }, { idempotencyKey: key })` on both attempts. For seven days the same token on the same host can recover the original response with the same method, path and exact body bytes. [Replaying a key](/hostbox/guide/12-the-api/#try-it-ask-twice) can return the original `queued` response even after success.
- **Lost an exec reply?** An exec has no idempotency key. Check the command's effects before repeating it. A second call can repeat the work.
