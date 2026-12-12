import type { ApprovalPresenter } from "@anolisa/aw-sdk";

export interface PiWorkerOptions {
  /** Present a single-use policy request for the pinned built-in Bash tool. */
  onApprovalRequested?: ApprovalPresenter;
  /** Absolute .mjs file exporting createSession and runWorker (or run). */
  application: string;
  args?: string[];
  /** Absolute AW configuration used by the deployment controller. */
  configFile: string;
  /** Require a Pi 1.3.0 runWorker exporting the public Chat Completions awModelStream. */
  modelRequests?: boolean;
  /** Trusted descriptor for pi-worker-hooks, pi-worker-model or pi-worker-approvals. */
  descriptorFile?: string;
  target?: string;
  executable?: string;
  attachTimeoutMs?: number;
  /** Attach automatically when the configured Service is available (defaults to false). */
  automatic?: boolean;
}

/**
 * Start the application's Pi worker with an explicit SDK attach listener.
 * Strict tool-result output is admitted only for the verified SDK/Core releases.
 */
export function runPiWorker(options: PiWorkerOptions): Promise<void>;
