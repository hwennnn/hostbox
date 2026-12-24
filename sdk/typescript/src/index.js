const LONG_POLL_SECONDS = 25
const NEVER_CONNECTED = new Set(["ECONNREFUSED", "ENOTFOUND", "EAI_AGAIN", "UND_ERR_CONNECT_TIMEOUT"])
const EMPTY = new Set([204, 205, 304])
const env = globalThis.process?.env ?? {}

/** A refusal from hostboxd, or a failed operation. Branch on `code`. */
export class HostboxError extends Error {
  static code = "internal"

  constructor(error, status = null) {
    super(error.message ?? "")
    this.name = new.target.name
    this.error = error
    this.status = status
    this.code = error.code ?? new.target.code
    this.retryable = Boolean(error.retryable)
    this.retryAfterSeconds = error.retryAfterSeconds ?? null
    this.operationId = error.operationId ?? null
    this.requestId = error.requestId ?? null
  }
}

export const errorsByCode = {}

function coded(code) {
  const name = code.replace(/(?:^|_)(.)/g, (_, letter) => letter.toUpperCase())
  const kind = { [name]: class extends HostboxError { static code = code } }[name]
  errorsByCode[code] = kind
  return kind
}

export const BadRequest = coded("bad_request")
export const UnknownField = coded("unknown_field")
export const SpecNotAllowed = coded("spec_not_allowed")
export const FeatureDisabled = coded("feature_disabled")
export const MissingKey = coded("missing_key")
export const InvalidKey = coded("invalid_key")
export const InvalidTicket = coded("invalid_ticket")
export const PermissionDenied = coded("permission_denied")
export const NotFound = coded("not_found")
export const MissingParent = coded("missing_parent")
export const OperationConflict = coded("operation_conflict")
export const IdempotencyConflict = coded("idempotency_conflict")
export const MachineNotRunning = coded("machine_not_running")
export const MachineNotStopped = coded("machine_not_stopped")
export const DeleteConfirmationRequired = coded("delete_confirmation_required")
export const NameTaken = coded("name_taken")
export const UnsupportedOnRuntime = coded("unsupported_on_runtime")
export const DesktopNotRunning = coded("desktop_not_running")
export const ControlHeld = coded("control_held")
export const NotAFile = coded("not_a_file")
export const TooLarge = coded("too_large")
export const QuotaExceeded = coded("quota_exceeded")
export const ConcurrencyLimit = coded("concurrency_limit")
export const Internal = coded("internal")
export const NoCapacity = coded("no_capacity")
export const HostUnavailable = coded("host_unavailable")
export const NoSpace = coded("no_space")
export const Superseded = coded("superseded")
export const StartFailed = coded("start_failed")
export const ResumeFailed = coded("resume_failed")
export const SuspendFailed = coded("suspend_failed")
export const DiskFailed = coded("disk_failed")
export const EgressFailed = coded("egress_failed")
Object.freeze(errorsByCode)

/** A code this version does not know is still a HostboxError, with its code. */
export function raised(error, status = null) {
  return new (errorsByCode[error.code] ?? HostboxError)(error, status)
}

async function refused(response) {
  const body = await response.json().then((said) => said?.error, () => null)
  if (body && typeof body === "object") return raised(body, response.status)
  const said = { message: `HTTP ${response.status} with no error body` }
  return raised({ ...said, requestId: response.headers.get("x-request-id") }, response.status)
}

const waitDeadline = (timeout) => timeout == null ? Infinity : performance.now() + timeout * 1000
function pause(ms, stop) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      stop?.removeEventListener("abort", cancel)
      resolve()
    }, ms)
    function cancel() {
      clearTimeout(timer)
      reject(stop.reason)
    }
    stop?.addEventListener("abort", cancel, { once: true })
  })
}

/** A client of one hostboxd, from HOSTBOX_URL and HOSTBOX_TOKEN and nothing else. */
export class Hostbox {
  constructor({ url, token, fetch, retrySeconds = 10 } = {}) {
    this.url = (url || env.HOSTBOX_URL || "http://127.0.0.1:8817").replace(/\/+$/, "")
    token = token || (env.HOSTBOX_TOKEN ?? "").trim()
    this.headers = token ? { Authorization: `Bearer ${token}` } : {}
    this.fetch = fetch ?? globalThis.fetch
    this.retrySeconds = retrySeconds
  }

  /** Sends again only what cannot act twice: a read, a request under the same
   * Idempotency-Key, a connection never made, or what hostboxd calls retryable.
   * The whole body is read before it resolves, unless `stream` asks for it as it comes. */
  async send(method, path, { key, query = {}, json, body, headers = {}, seconds = LONG_POLL_SECONDS + 10, signal, stream, remaining, stop } = {}) {
    const url = new URL(this.url + path)
    for (const [name, value] of Object.entries(query)) {
      for (const one of [value].flat()) if (one != null) url.searchParams.append(name, String(one))
    }
    headers = { ...this.headers, ...headers, ...(key && { "Idempotency-Key": key }) }
    if (json !== undefined) [body, headers["Content-Type"]] = [JSON.stringify(json), "application/json"]
    const deadline = performance.now() + this.retrySeconds * 1000
    for (let attempt = 0; ; attempt++) {
      let error
      let ms = seconds * 1000
      if (remaining) {
        const left = remaining()
        url.searchParams.set("wait", `${Math.ceil(Math.min(left / 1000, LONG_POLL_SECONDS))}s`)
        ms = Math.min(ms, Math.ceil(left))
      }
      const poll = stop && new AbortController()
      const timer = poll && setTimeout(() => poll.abort(), ms)
      const cancel = () => {
        clearTimeout(timer)
        poll.abort(stop.reason)
      }
      stop?.addEventListener("abort", cancel, { once: true })
      try {
        const asked = { method, headers, body, signal: signal ?? poll?.signal ?? AbortSignal.timeout(ms) }
        const response = await this.fetch(url, asked)
        if (stop?.aborted) {
          await response.body?.cancel()
          throw stop.reason
        }
        if (response.ok && stream) return response
        if (response.ok) return new Response(EMPTY.has(response.status) ? null : await response.arrayBuffer(), response)
        error = await refused(response)
      } catch (cause) {
        stop?.throwIfAborted()
        const again = method === "GET" || Boolean(key) || NEVER_CONNECTED.has(cause?.cause?.code)
        const said = `cannot reach hostboxd at ${this.url}: ${cause?.cause?.message ?? cause?.message}`
        error = raised({ code: "host_unavailable", message: said, retryable: again })
      } finally {
        if (poll) {
          clearTimeout(timer)
          stop.removeEventListener("abort", cancel)
        }
      }
      let delay = (error.retryAfterSeconds || 0.1 * 2 ** attempt) * 1000
      if (remaining) delay = Math.min(delay, Math.ceil(remaining()))
      if (!error.retryable || performance.now() + delay > deadline) throw error
      await pause(delay, stop)
    }
  }

  async operate(method, path, { idempotencyKey, timeout, ...sent } = {}) {
    const key = idempotencyKey || `hostbox-sdk-${crypto.randomUUID()}`
    const response = await this.send(method, path, { ...sent, key })
    return this.wait(await response.json(), response, timeout)
  }

  /** Resolves with the operation once it ends, or with a machine answered in its place. */
  async wait(operation, response, timeout, deadline = waitDeadline(timeout), stop) {
    if (!("machineId" in operation)) return operation
    const remaining = () => {
      stop?.throwIfAborted()
      const left = deadline - performance.now()
      if (left <= 0) {
        const said = `operation ${operation.id} is still ${operation.state} after ${timeout} seconds`
        throw new DOMException(said, "TimeoutError")
      }
      return left
    }
    while (operation.state !== "succeeded" && operation.state !== "failed") {
      response = await this.send("GET", `/v1/operations/${encodeURIComponent(operation.id)}`, { remaining, stop })
      const answer = await response.json()
      remaining()
      operation = answer
    }
    if (operation.state === "failed") {
      const ids = { operationId: operation.id, requestId: response.headers.get("x-request-id") }
      throw raised({ ...operation.error, ...ids })
    }
    return operation
  }

  /** Resolves once the machine is ready: running, or stopped if asked for. */
  async create(body = {}, options = {}) {
    const made = await this.operate("POST", "/v1/machines", { ...options, json: body })
    return new Machine(this, made.machine)
  }

  async get(machine) {
    const response = await this.send("GET", `/v1/machines/${encodeURIComponent(machine)}`)
    return new Machine(this, await response.json())
  }

  /** Every machine, newest first: those with each label in `metadata`. */
  async list({ state, metadata = {} } = {}) {
    const query = { limit: 200, state, metadata: Object.entries(metadata).map(([k, v]) => `${k}:${v}`) }
    const found = []
    for (;;) {
      const page = await (await this.send("GET", "/v1/machines", { query })).json()
      found.push(...page.machines.map((data) => new Machine(this, data)))
      if (!page.nextCursor) return found
      query.cursor = page.nextCursor
    }
  }

  async snapshot(snapshot) {
    return (await this.send("GET", `/v1/snapshots/${encodeURIComponent(snapshot)}`)).json()
  }
}

export class Machine {
  constructor(hostbox, data) {
    this.hostbox = hostbox
    this.data = data
    this.path = `/v1/machines/${encodeURIComponent(data.id)}`
  }

  get id() { return this.data.id }
  get name() { return this.data.name }
  get state() { return this.data.state }

  async act(action, options = {}, json = undefined) {
    const answer = await this.hostbox.operate("POST", `${this.path}/${action}`, { ...options, json })
    this.data = answer.machine ?? answer
    return this
  }

  start(options) { return this.act("start", options) }
  suspend(options) { return this.act("suspend", options) }
  resume(options) { return this.act("resume", options) }

  /** Ends the processes and keeps the disk. `timeoutSeconds` is the grace. */
  stop({ timeoutSeconds, ...options } = {}) {
    return this.act("stop", options, timeoutSeconds == null ? undefined : { timeoutSeconds })
  }

  async delete(options = {}) {
    const headers = { "X-Confirm-Delete": this.id }
    await this.hostbox.operate("DELETE", this.path, { ...options, headers })
  }

  /** Sent again only when nothing ran. A non-zero exit is a result, and
   * `truncated` says when stdout or stderr passed 1 MiB and was cut. */
  async exec(command, options = {}) {
    const json = execBody(command, options)
    const sent = { json, seconds: json.timeoutSeconds + 30 }
    return (await this.hostbox.send("POST", `${this.path}/exec`, sent)).json()
  }

  async readFile(path) {
    const sent = { query: { path }, seconds: 3600 }
    const response = await this.hostbox.send("GET", `${this.path}/files/content`, sent)
    return new Uint8Array(await response.arrayBuffer())
  }

  /** Writes the whole file or leaves the old one, and resolves with its path and size. */
  async writeFile(path, data, { parents = false, mode } = {}) {
    const query = { path, parents: parents ? "true" : undefined, mode }
    const headers = { "Content-Type": "application/octet-stream" }
    const sent = { query, body: data, headers, seconds: 3600 }
    return (await this.hostbox.send("PUT", `${this.path}/files`, sent)).json()
  }

  /** Copies a stopped machine's disk. */
  async saveSnapshot(name, options = {}) {
    const saved = await this.hostbox.operate("POST", `${this.path}/snapshots`, { ...options, json: { name } })
    return this.hostbox.snapshot(saved.snapshotId)
  }

  /** Copies a stopped machine into `name-1` to `name-N`, each stopped. */
  async fork(name, count = 1, { idempotencyKey, timeout } = {}) {
    const key = idempotencyKey || `hostbox-sdk-${crypto.randomUUID()}`
    const began = await this.hostbox.send("POST", `${this.path}/fork`, { key, json: { name, count } })
    const { operations } = await began.json()
    const deadline = waitDeadline(timeout)
    const children = operations.map(() => new AbortController())
    try {
      const ended = await Promise.all(operations.map((op, i) =>
        this.hostbox.wait(op, began, timeout, deadline, children[i].signal)))
      return ended.map((op) => new Machine(this.hostbox, op.machine))
    } catch (error) {
      for (const child of children) child.abort(error)
      throw error
    }
  }

  /** Yields the output as it comes, uncut, then one exit. Leaving early ends the command. */
  async *execStream(command, options = {}) {
    const idle = new AbortController()
    let timer
    const wake = () => { clearTimeout(timer); timer = setTimeout(() => idle.abort(), 45_000) }
    try {
      wake()
      const sent = { json: execBody(command, options), headers: { Accept: "text/event-stream" }, signal: idle.signal, stream: true }
      const response = await this.hostbox.send("POST", `${this.path}/exec`, sent)
      const decoder = new TextDecoder()
      let event = "", buffer = ""
      for await (const chunk of response.body) {
        wake()
        const lines = (buffer + decoder.decode(chunk, { stream: true })).split("\n")
        buffer = lines.pop()
        for (const line of lines.map((l) => l.replace(/\r$/, ""))) {
          if (line.startsWith("event: ")) event = line.slice(7)
          if (!line.startsWith("data: ")) continue
          const data = JSON.parse(line.slice(6))
          if (event === "error") throw raised(data.error)
          if (event === "exit") return yield { type: "exit", ...data }
          yield { type: event, data: data.data }
        }
      }
    } catch (error) {
      if (error instanceof HostboxError) throw error
    } finally {
      clearTimeout(timer)
      idle.abort()
    }
    // The stream ended with no exit: what the command did is not known.
    const said = "the exec stream ended before its exit; the command may still run"
    throw raised({ code: "host_unavailable", message: said, retryable: false })
  }
}

function execBody(command, { cwd, envs, stdin, timeoutSeconds = 60 } = {}) {
  return { [typeof command === "string" ? "cmd" : "argv"]: command, cwd, envs, stdin, timeoutSeconds }
}
