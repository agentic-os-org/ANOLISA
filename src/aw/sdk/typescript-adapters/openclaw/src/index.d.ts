import type { ApprovalPresenter } from "@anolisa/aw-sdk";

/** Install for the pinned OpenClaw foreground Gateway before it loads its modules. */
export function installOpenClawExecApprovals(options: {
  configFile: string;
  descriptorFile?: string;
  target?: string;
  executable?: string;
  onApprovalRequested: ApprovalPresenter;
}): Promise<{ close(): Promise<void> }>;

/** Add this directory to the foreground Gateway configuration in plugins.load.paths. */
export const openClawApprovalPluginDirectory: string;
