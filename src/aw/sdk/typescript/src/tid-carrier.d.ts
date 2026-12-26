import type { Task } from "./index.js";

type Deferred = PromiseLike<unknown> | Iterator<unknown> | AsyncIterator<unknown> | AsyncIterable<unknown>;

/** A direct writer owns its mapping until close. */
export function createSessionWriter(fd: number): {
  (identity: { instanceId: string; sessionId: string; sessionEpoch: string } | null): boolean;
  close(): void;
};

/** Publishes trusted AW session identity on the calling Linux thread. */
export class TidCarrier {
  private constructor();
  /** Borrow a writable BPF array or private test file during construction. */
  static fromFd(fd: number, registryPath: string): TidCarrier;
  static fromBpfPin(pin: string, registryPath: string): TidCarrier;
  /** File-backed test fixture without kernel enforcement. */
  static fromMmapFile(file: string, registryPath: string): TidCarrier;
  /** Release the mapping after all calls finish. Repeated closes are safe. */
  close(): void;
  /** Only synchronous operations on the current thread, including child creation. */
  runToolSync<T>(
    task: Task,
    sessionId: string,
    sessionEpoch: string,
    fn: () => T & (T extends Deferred ? never : unknown),
  ): T;
}

/** The SDK instance and the session generation supplied at dispatch. */
export interface SessionIdentity {
  readonly instanceId: string;
  readonly sessionId: string;
  readonly sessionEpoch: string;
}

/** A trusted Task and session key for repeated or concurrent tool calls. */
export interface SessionBinding {
  run<T>(operation: () => T): Promise<Awaited<T>>;
  /** Reject new calls. With revokeOnClose, expire callbacks and pending publication too. */
  close(): void;
}

/** Publish while the operation runs and while its Promise callbacks resume. */
export class AsyncSessionCarrier {
  constructor(
    publish: (identity: SessionKeyIdentity | null) => boolean,
    options?: { revokeOnClose?: boolean },
  );
  /** True while an accepted operation is still pending or executing. */
  readonly busy: boolean;
  bindSession(task: Task, sessionKey: string): SessionBinding;
  /** Call inside runTool or a binding's run. Each callback belongs to one call. */
  bindCallback<This, Args extends unknown[], Result>(
    callback: (this: This, ...args: Args) => Result,
  ): (this: This, ...args: Args) => Result;
  runTool<T>(task: Task, sessionKey: string, operation: () => T): Promise<Awaited<T>>;
}

/** A synchronous writer must return true after it sets or clears the marker. */
export class SessionCarrier {
  constructor(publish: (identity: SessionIdentity | null) => boolean);
  runToolSync: TidCarrier["runToolSync"];
}

/** A trusted key that remains unique through the session lifetime. */
export interface SessionKeyIdentity {
  readonly instanceId: string;
  readonly sessionKey: string;
}

/** Bind the authenticated AgentSight v3 table to one AW instance. */
export function createSightSessionWriter(fd: number, handoff: unknown, binding: {
  registrationId: string;
  awInstanceId: string;
  /** Allow a private 0600 file for ABI tests only. */
  testFile?: boolean;
}): {
  (identity: SessionKeyIdentity | null): boolean;
  runToolSync<T>(
    task: Task,
    sessionKey: string,
    fn: () => T & (T extends Deferred ? never : unknown),
  ): T;
  close(): void;
};

/** Block during worker setup until one authenticated v3 handoff or an error. */
export function connectSightSessionWriterSync(options: {
  /** Defaults to AW_SIGHT_CARRIER_SOCKET or /run/agent-sec-core/carrier.sock. */
  socketPath?: string;
  /** Expected listener UID from trusted deployment settings. */
  peerUid: number;
  /** Optional expected UUIDs from an independent registration record. */
  registrationId?: string;
  instanceKey?: string;
  awInstanceId: string;
  /** Receive timeout in milliseconds, from 1 to 60000. Default 1000. */
  timeoutMs?: number;
}): ReturnType<typeof createSightSessionWriter>;

/** Trusted settings override AW_SIGHT_CARRIER_* environment values. */
export interface SightDeployment {
  /** With no explicit carrier options, only ENABLED=1 opts in. */
  enabled?: boolean;
  /** Use the admitted root or compare it with AW_INSTANCE_ID. */
  task?: Task;
  awInstanceId?: string;
  /** Socket delivery uses SOCKET and requires PEER_UID. */
  socketPath?: string;
  peerUid?: number;
  timeoutMs?: number;
  /** Independent REGISTRATION_ID and INSTANCE_KEY UUIDs. */
  registrationId?: string;
  instanceKey?: string;
  /** An inherited FD requires the trusted handoff and registration ID. */
  fd?: number;
  handoff?: unknown;
}

/** Each binding revokes future publication and callback entry on close. */
export function openOptionalSightSessionWriterSync(options?: SightDeployment):
  (ReturnType<typeof createSightSessionWriter> &
    Pick<AsyncSessionCarrier, "bindSession" | "bindCallback">) | null;
