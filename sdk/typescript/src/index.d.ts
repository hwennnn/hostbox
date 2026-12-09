export type MachineState =
  | "creating" | "starting" | "running" | "stopping" | "stopped" | "suspending"
  | "suspended" | "resuming" | "deleting" | "deleted" | "error"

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

export interface CreateBody {
  name?: string; templateId?: string; snapshotId?: string; vcpus?: number; memMiB?: number
  persistentDiskGiB?: number; desiredState?: "running" | "stopped"; priority?: "batch" | "interactive"
  idleAction?: "stop" | "suspend" | "none"; idleAfterSeconds?: number; maxRunMinutes?: number
  startOnBoot?: boolean; deleteAfterSeconds?: number; egress?: { mode: "none" | "allowlist"; hosts?: string[] }
  secrets?: string[]; env?: Record<string, string>; metadata?: Record<string, string>; failFast?: boolean
}

/** `timeout` bounds the wait in seconds; `idempotencyKey` replaces the SDK's own. */
export interface Waiting { idempotencyKey?: string; timeout?: number }

export interface ExecOptions { cwd?: string; envs?: Record<string, string>; stdin?: string; timeoutSeconds?: number }

export interface ExecResult {
  id: string; stdout: string; stderr: string; exitCode: number; signal: number | null
  timedOut: boolean; truncated: boolean; oomKilled: boolean; durationMs: number
  egressRefused?: string[]
}

export type Output = { type: "stdout" | "stderr"; data: string }
export type Exit = { type: "exit" } & Omit<ExecResult, "stdout" | "stderr" | "truncated">

export interface Snapshot {
  id: string; name: string; machineId: string; template: { id: string; version: string }
  persistentDiskGiB: number; state: "saving" | "ready" | "deleting" | "missing"; sizeBytes: number | null
  createdAt: string; tokenId: string | null
}

export class Hostbox {
  constructor(options?: { url?: string; token?: string; fetch?: typeof fetch; retrySeconds?: number })
  readonly url: string
  retrySeconds: number
  create(body?: CreateBody, options?: Waiting): Promise<Machine>
  get(machine: string): Promise<Machine>
  list(filter?: { state?: MachineState; metadata?: Record<string, string> }): Promise<Machine[]>
  snapshot(snapshot: string): Promise<Snapshot>
}

export class Machine {
  constructor(hostbox: Hostbox, data: MachineData)
  data: MachineData
  readonly id: string; readonly name: string; readonly state: MachineState
  start(options?: Waiting): Promise<this>
  stop(options?: Waiting & { timeoutSeconds?: number }): Promise<this>
  suspend(options?: Waiting): Promise<this>
  resume(options?: Waiting): Promise<this>
  delete(options?: Waiting): Promise<void>
  exec(command: string | string[], options?: ExecOptions): Promise<ExecResult>
  execStream(command: string | string[], options?: ExecOptions): AsyncGenerator<Output | Exit, void>
  readFile(path: string): Promise<Uint8Array>
  writeFile(path: string, data: Uint8Array | string, options?: { parents?: boolean; mode?: string }): Promise<{ path: string; size: number }>
  saveSnapshot(name: string, options?: Waiting): Promise<Snapshot>
  fork(name: string, count?: number, options?: Waiting): Promise<Machine[]>
}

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

export const errorsByCode: Readonly<Record<string, typeof HostboxError>>
export function raised(error: ErrorBody, status?: number | null): HostboxError

export class BadRequest extends HostboxError {}
export class UnknownField extends HostboxError {}
export class SpecNotAllowed extends HostboxError {}
export class FeatureDisabled extends HostboxError {}
export class MissingKey extends HostboxError {}
export class InvalidKey extends HostboxError {}
export class InvalidTicket extends HostboxError {}
export class PermissionDenied extends HostboxError {}
export class NotFound extends HostboxError {}
export class MissingParent extends HostboxError {}
export class OperationConflict extends HostboxError {}
export class IdempotencyConflict extends HostboxError {}
export class MachineNotRunning extends HostboxError {}
export class MachineNotStopped extends HostboxError {}
export class DeleteConfirmationRequired extends HostboxError {}
export class NameTaken extends HostboxError {}
export class UnsupportedOnRuntime extends HostboxError {}
export class DesktopNotRunning extends HostboxError {}
export class ControlHeld extends HostboxError {}
export class NotAFile extends HostboxError {}
export class TooLarge extends HostboxError {}
export class QuotaExceeded extends HostboxError {}
export class ConcurrencyLimit extends HostboxError {}
export class Internal extends HostboxError {}
export class NoCapacity extends HostboxError {}
export class HostUnavailable extends HostboxError {}
export class NoSpace extends HostboxError {}
export class Superseded extends HostboxError {}
export class StartFailed extends HostboxError {}
export class ResumeFailed extends HostboxError {}
export class SuspendFailed extends HostboxError {}
export class DiskFailed extends HostboxError {}
export class EgressFailed extends HostboxError {}
