import type { ApprovalPresenter } from "./index.js";
import type { Readable, Writable } from "node:stream";

/** Run a fresh-thread Codex stdio worker under the application's process identity. */
interface WorkerOptions {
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
}

interface Worker {
  done: Promise<void>;
  close(): Promise<void>;
}

export function startCodexWorker(options: WorkerOptions & { onApprovalRequested: ApprovalPresenter }): Promise<Worker & {
  /** Await once for each complete call before releasing any executable Responses item or delta. */
  gateToolCall<T extends Record<string, unknown>>(threadId: string, turnId: string, item: T): Promise<Readonly<T>>;
}>;
export function startCodexWorker(options: WorkerOptions): Promise<Worker>;
