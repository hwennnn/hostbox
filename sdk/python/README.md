# hostbox-sdk

A Python client of the [hostbox HTTP API](https://github.com/hwennnn/hostbox/blob/main/docs/spec/api.md), on `httpx` alone.

Use Python 3.11 or newer with `sdk/python` installed from the matching checkout. For a local trial, follow [the SDK lab](../../docs/clients.md). Otherwise choose a disposable host with a free slot and no machine named `demo`. Set `HOSTBOX_URL` and `HOSTBOX_TOKEN` for that same host before running. If creation times out or deletion fails, check the operation and machine ID on that host before cleanup.

From the checked repository root, run `uv sync --locked` and save this example as `example.py` outside the checkout. Run it with `.venv/bin/python /path/to/example.py`. Replace the path with your own. Expect exit code `0` and `hello`.

```python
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
```

`Hostbox()` reads the address from `HOSTBOX_URL`, by default `http://127.0.0.1:8817`, and an agent token from `HOSTBOX_TOKEN`, which `hostbox token create` makes. It reads no file and no keychain.

- `create`, `start`, `stop`, `suspend`, `resume`, `delete`, `save_snapshot`, and `fork` return when their operation ends, and `create` returns a machine in the requested state. `timeout=` sets a polling budget in seconds after submission returns. Poll retries and all fork children share it. HTTPX limits inactivity per phase. The SDK checks between response chunks, so a blocking read can delay `TimeoutError` beyond the budget. The error names the pending operation. Stopping the wait leaves server operations running.
- The SDK reuses the original `Idempotency-Key` when it retries a keyed request automatically. A new call generates a fresh key by default. To resume after a lost reply, save a unique key before the first call and supply it with `idempotency_key=` on both calls. For seven days, the same caller on the same host can replay the same method, path and exact body bytes to recover the first response.
- `exec` answers `exit_code`, `stdout`, `stderr`, and `truncated`, which says when either passed 1 MiB and was cut. A non-zero exit is a result. The SDK can retry an exec if it never connected or the host returned a retryable refusal. If the reply is lost after execution began, check the effects before running it again. `exec_stream` yields each `Output` as it comes, uncut, then one `Exit`. `write_file` and `read_file` move bytes whole.
- A refusal, or a failed operation, raises the exception named for its code, such as `NotFound` or `StartFailed`, each a `HostboxError` with `code`, `message`, `retryable`, `retry_after_seconds`, `operation_id`, and `request_id`.
