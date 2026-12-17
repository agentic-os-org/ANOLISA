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

/** A synchronous writer must return true after it sets or clears the marker. */
export class SessionCarrier {
  constructor(publish: (identity: SessionIdentity | null) => boolean);
  runToolSync: TidCarrier["runToolSync"];
}
