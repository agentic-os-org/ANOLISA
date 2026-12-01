import type { Readable, Writable } from "node:stream";

/** Run a fresh-thread Codex stdio worker under the application's process identity. */
export function startCodexWorker(options: {
  configFile: string;
  descriptorFile: string;
  target?: string;
  executable: string;
  awExecutable: string;
  /** Static native model catalog for result replacement and withholding. */
  modelCatalogFile?: string;
  port: number;
  gateway: { provider: string; name: string; envKey: string };
  cwd?: string;
  environment?: Record<string, string>;
  attachTimeoutMs?: number;
  input?: Readable;
  output?: Writable;
}): Promise<{ done: Promise<void>; close(): Promise<void> }>;
