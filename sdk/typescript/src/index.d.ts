/** Current lifecycle state, which may differ from the requested state. */
export type MachineState =
  | "creating" | "starting" | "running" | "stopping" | "stopped" | "suspending"
  | "suspended" | "resuming" | "deleting" | "deleted" | "error"

/** Machine details at the time of the last response. */
export interface MachineData {
  id: string; name: string; state: MachineState; desiredState: "running" | "stopped" | "suspended" | "deleted"
  revision: number; operationId: string | null
  template: { id: string; version: string; digest: string; newerVersion: string | null }
  spec: { vcpus: number; memMiB: number; persistentDiskGiB: number }
  storage: { mountPath: string; persistent: boolean; limitEnforced: boolean; usedBytes: number | null }
  runtime: { kind: string; ready: boolean; instanceId: string | null; processesPreserved: boolean }
  capabilities: Record<"suspend" | "liveSnapshot" | "diskLimit" | "rootInGuest" | "copyOnWrite" | "desktop", boolean>
  slotHeld: boolean; priority: "batch" | "interactive"; idleAction: "stop" | "suspend" | "none"
  idleAfterSeconds: number; maxRunMinutes: number; startOnBoot: boolean; deleteAt: string | null
  egress: { mode: "none" | "allowlist"; hosts: string[] }; secrets: string[]
  metadata: Record<string, string>; env: Record<string, string>; snapshotId: string | null
  tokenId: string | null; lastError: { code: string; message: string; at: string | null } | null
  autoStoppedAt: string | null; lastActivityAt: string | null; runStartedAt: string | null
  readyAt: string | null; createdAt: string; updatedAt: string
}

/** Settings for a new machine. The server supplies omitted defaults. */
export interface CreateBody {
  name?: string; templateId?: string; snapshotId?: string; vcpus?: number; memMiB?: number
  persistentDiskGiB?: number; desiredState?: "running" | "stopped"; priority?: "batch" | "interactive"
  idleAction?: "stop" | "suspend" | "none"; idleAfterSeconds?: number; maxRunMinutes?: number
  startOnBoot?: boolean; deleteAfterSeconds?: number; egress?: { mode: "none" | "allowlist"; hosts?: string[] }
  secrets?: string[]; env?: Record<string, string>; metadata?: Record<string, string>; failFast?: boolean
}

/** `timeout` gives all polls and retries a shared budget in seconds after submission.
 * Expiry stops waiting locally. `idempotencyKey` replaces the SDK's own. */
export interface Waiting { idempotencyKey?: string; timeout?: number }

/** Guest working directory, environment, input and execution time limit. */
export interface ExecOptions { cwd?: string; envs?: Record<string, string>; stdin?: string; timeoutSeconds?: number }

/** Captured output and exit status, including whether output was cut short. */
export interface ExecResult {
  id: string; stdout: string; stderr: string; exitCode: number; signal: number | null
  timedOut: boolean; truncated: boolean; oomKilled: boolean; durationMs: number
  egressRefused?: string[]
}

/** One chunk of a streamed command. */
export type Output = { type: "stdout" | "stderr"; data: string }
/** Final event of a streamed command. */
export type Exit = { type: "exit" } & Omit<ExecResult, "stdout" | "stderr" | "truncated">

/** A point-in-time copy of a stopped machine's disk. */
export interface Snapshot {
  id: string; name: string; machineId: string; template: { id: string; version: string }
  persistentDiskGiB: number; state: "saving" | "ready" | "deleting" | "missing"; sizeBytes: number | null
  createdAt: string; tokenId: string | null
}

/** Client for one hostboxd. Defaults to HOSTBOX_URL and HOSTBOX_TOKEN. */
export class Hostbox {
  constructor(options?: { url?: string; token?: string; fetch?: typeof fetch; retrySeconds?: number })
  readonly url: string
  retrySeconds: number
  /** Create a machine and wait for its requested state. */
  create(body?: CreateBody, options?: Waiting): Promise<Machine>
  /** Fetch a machine by name or ID. */
  get(machine: string): Promise<Machine>
  /** Fetch all pages matching the state and every supplied label. */
  list(filter?: { state?: MachineState; metadata?: Record<string, string> }): Promise<Machine[]>
  /** Look up a saved disk by name or ID. */
  snapshot(snapshot: string): Promise<Snapshot>
}

/** Machine handle refreshed in place by lifecycle actions. */
export class Machine {
  constructor(hostbox: Hostbox, data: MachineData)
  data: MachineData
  readonly id: string; readonly name: string; readonly state: MachineState
  /** Start the machine and wait for it to be ready. */
  start(options?: Waiting): Promise<this>
  /** End guest processes and keep the disk. timeoutSeconds sets the grace period. */
  stop(options?: Waiting & { timeoutSeconds?: number }): Promise<this>
  /** Save the running guest for later restoration. */
  suspend(options?: Waiting): Promise<this>
  /** Restore a suspended guest and wait for it to be ready. */
  resume(options?: Waiting): Promise<this>
  /** Permanently remove the machine and its disk. */
  delete(options?: Waiting): Promise<void>
  /** Run a shell string or argument vector. A nonzero exit is a result. */
  exec(command: string | string[], options?: ExecOptions): Promise<ExecResult>
  /** Yield output chunks followed by one exit event. */
  execStream(command: string | string[], options?: ExecOptions): AsyncGenerator<Output | Exit, void>
  /** Read the complete guest file as bytes. */
  readFile(path: string): Promise<Uint8Array>
  /** Replace a file atomically, optionally creating parent directories. */
  writeFile(path: string, data: Uint8Array | string, options?: { parents?: boolean; mode?: string }): Promise<{ path: string; size: number }>
  /** Copy a stopped machine's disk into a named snapshot. */
  saveSnapshot(name: string, options?: Waiting): Promise<Snapshot>
  /** Create stopped copies with numbered names. */
  fork(name: string, count?: number, options?: Waiting): Promise<Machine[]>
}

/** Error details from an HTTP request or failed operation. */
export interface ErrorBody {
  code?: string; message?: string; retryable?: boolean; retryAfterSeconds?: number | null
  operationId?: string | null; requestId?: string | null; [field: string]: unknown
}

/** A refusal from hostboxd, or a failed operation. Branch on `code`. */
export class HostboxError extends Error {
  static readonly code: string
  constructor(error: ErrorBody, status?: number | null)
  readonly error: ErrorBody; readonly status: number | null; readonly code: string
  readonly retryable: boolean; readonly retryAfterSeconds: number | null
  readonly operationId: string | null; readonly requestId: string | null
}

/** Lookup table for server error codes. */
export const errorsByCode: Readonly<Record<string, typeof HostboxError>>
/** Preserve unknown error codes on the base HostboxError. */
export function raised(error: ErrorBody, status?: number | null): HostboxError

/** The request has invalid syntax or field values. */
export class BadRequest extends HostboxError {}
/** The request contains a field the server does not recognize. */
export class UnknownField extends HostboxError {}
/** The requested machine settings fall outside the host policy. */
export class SpecNotAllowed extends HostboxError {}
/** The host has disabled this feature. */
export class FeatureDisabled extends HostboxError {}
/** The request lacks an authentication credential. */
export class MissingKey extends HostboxError {}
/** The supplied credential was rejected. */
export class InvalidKey extends HostboxError {}
/** The access ticket is invalid or has expired. */
export class InvalidTicket extends HostboxError {}
/** The credential lacks permission for this action. */
export class PermissionDenied extends HostboxError {}
/** The requested resource could not be found. */
export class NotFound extends HostboxError {}
/** The destination directory does not exist. */
export class MissingParent extends HostboxError {}
/** Another operation conflicts with this request. */
export class OperationConflict extends HostboxError {}
/** The same idempotency key was used for a different request. */
export class IdempotencyConflict extends HostboxError {}
/** The action requires a running machine. */
export class MachineNotRunning extends HostboxError {}
/** The action requires a stopped machine. */
export class MachineNotStopped extends HostboxError {}
/** X-Confirm-Delete must match the machine or snapshot ID or name. */
export class DeleteConfirmationRequired extends HostboxError {}
/** Another resource already uses this name. */
export class NameTaken extends HostboxError {}
/** The selected runtime cannot perform this action. */
export class UnsupportedOnRuntime extends HostboxError {}
/** The desktop is unavailable on this machine. */
export class DesktopNotRunning extends HostboxError {}
/** Another client holds the desktop controls. */
export class ControlHeld extends HostboxError {}
/** The requested path does not refer to a regular file. */
export class NotAFile extends HostboxError {}
/** The request or file exceeds the size limit. */
export class TooLarge extends HostboxError {}
/** The request would exceed a quota. */
export class QuotaExceeded extends HostboxError {}
/** Too many requests are already in progress. */
export class ConcurrencyLimit extends HostboxError {}
/** The server encountered an unexpected failure. */
export class Internal extends HostboxError {}
/** The pool cannot currently accommodate this request. */
export class NoCapacity extends HostboxError {}
/** The host or its runtime could not be reached. */
export class HostUnavailable extends HostboxError {}
/** The host lacks enough free storage. */
export class NoSpace extends HostboxError {}
/** A newer request replaced the operation. */
export class Superseded extends HostboxError {}
/** The guest failed to start. */
export class StartFailed extends HostboxError {}
/** The guest could not be restored from suspension. */
export class ResumeFailed extends HostboxError {}
/** The guest could not be suspended. */
export class SuspendFailed extends HostboxError {}
/** The operation failed while managing the guest disk. */
export class DiskFailed extends HostboxError {}
/** The host could not configure outbound access. */
export class EgressFailed extends HostboxError {}
