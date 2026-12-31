/** The handle returned by the Node carrier for one admitted Task. */
export interface QoderSessionBinding {
  run<T>(operation: () => T): Promise<Awaited<T>>;
  close(): void;
}

/** Install once in the worker preload. Use public Hooks for per-call decisions. */
export function installQoderSessionDispatch(options: {
  runtimeSha256: string;
  launcher?: {
    readonly path: string;
    readonly sha256: string;
    readonly runtimePath: string;
  };
}): {
  /** The verified worker requested the scoped import. */
  readonly loaded: boolean;
  readonly active: number;
  /** Bind before submission. Call the returned function after all requests drain. */
  bind(nativeSessionId: string, binding: QoderSessionBinding): () => void;
  close(): void;
};
