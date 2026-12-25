# hostbox-sdk

A TypeScript client of the [hostbox HTTP API](https://github.com/hwennnn/hostbox/blob/main/docs/spec/api.md), on the platform's `fetch` alone, for Node 20 and newer. It is not published to a registry: depend on this folder.

Run the example as an ES module. For a local trial, follow [the SDK lab](../../docs/clients.md). Otherwise choose a disposable host with a free slot and no machine named `demo`. Set `HOSTBOX_URL` and `HOSTBOX_TOKEN` for that same host before running. If creation times out or deletion fails, check the operation and machine ID on that host before cleanup.

Save the example as `example.mjs` outside the checkout. From the checked repository root, run `(cd sdk/typescript && node --input-type=module < /path/to/example.mjs)`. This uses the package in this checkout without a registry install. Replace the path with your own. Expect exit code `0` and `hello`.

```js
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
```

`new Hostbox()` reads the address from `HOSTBOX_URL`, by default `http://127.0.0.1:8817`, and an agent token from `HOSTBOX_TOKEN`, which `hostbox token create` makes. It reads no file and no keychain.

- `create`, `start`, `stop`, `suspend`, `resume`, `delete`, `saveSnapshot`, and `fork` resolve when their operation ends, and `create` resolves to a machine in the requested state. `{ timeout }` sets a polling budget in seconds after submission returns. Poll retries and all fork children share it. Timer scheduling and how quickly `fetch` handles aborts can delay `TimeoutError`, which names the pending operation. If a fork child fails, the SDK stops waiting for its siblings. Stopping the wait leaves server operations running.
- The SDK reuses the original `Idempotency-Key` when it retries a keyed request automatically. A new call generates a fresh key by default. To resume after a lost reply, save a unique key before the first call and supply it with `{ idempotencyKey }` on both calls. For seven days, the same caller on the same host can replay the same method, path and exact body bytes to recover the first response.
- `exec` resolves with `exitCode`, `stdout`, `stderr`, and `truncated`, which says when either passed 1 MiB and was cut. A non-zero exit is a result. The SDK can retry an exec if it never connected or the host returned a retryable refusal. If the reply is lost after execution began, check the effects before running it again. `execStream` yields each `{ type: "stdout" | "stderr", data }` as it comes, uncut, then one `{ type: "exit", exitCode, ... }`, and rejects if the stream ends before it. `writeFile` and `readFile` move bytes whole.
- A refusal, or a failed operation, rejects with the error class named for its code, such as `NotFound` or `StartFailed`, each a `HostboxError` with `code`, `message`, `retryable`, `retryAfterSeconds`, `operationId`, and `requestId`.
