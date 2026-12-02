import type { Task } from "./index.js";

type Deferred = PromiseLike<unknown> | Iterator<unknown> | AsyncIterator<unknown> | AsyncIterable<unknown>;

/** Publishes trusted AW session identity on the calling Linux thread. */
export class TidCarrier {
  private constructor();
  static fromBpfPin(pin: string, registryPath: string): TidCarrier;
  /** File-backed test fixture without kernel enforcement. */
  static fromMmapFile(file: string, registryPath: string): TidCarrier;
  /** Only synchronous operations on the current thread, including child creation. */
  runToolSync<T>(
    task: Task,
    sessionId: string,
    sessionEpoch: string,
    fn: () => T & (T extends Deferred ? never : unknown),
  ): T;
}
